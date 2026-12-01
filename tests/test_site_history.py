"""Static-site version history and rollback (feature 04): publishing keeps what it replaced
(bounded), rollback swaps a version back in and changes the sha the edge sees, and versions
never cross accounts."""

import contextlib
import hashlib
import io
import zipfile

import pytest
from sqlalchemy import func, select

from app import security, service, settings_store
from app.api_auth import generate_key
from app.models import ApiKey, Event, StaticSite, StaticSiteVersion, User

EDGE = {"Authorization": "Bearer edge-test-token"}


def _index(bundle: bytes) -> bytes:
    return zipfile.ZipFile(io.BytesIO(bundle)).read("index.html")


def _key(db, user):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=user.id, name="k", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


def _publish(db, user, name, body):
    return service.publish_site(db, user, name, files={"index.html": f"<h1>{body}</h1>"})


def _versions(db, name=None):
    q = select(func.count(StaticSiteVersion.id))
    if name:
        q = q.join(StaticSite).where(StaticSite.name == name)
    return db.scalar(q)


@pytest.fixture
def flag_on(db):
    settings_store.set(db, "feature_site_history", True)
    db.commit()
    yield
    settings_store.reset()


def test_first_publish_keeps_nothing_and_a_change_keeps_the_previous_bundle(db, seeded, flag_on):
    user = seeded["user"]
    one = _publish(db, user, "blog", "one")
    assert _versions(db) == 0
    two = _publish(db, user, "blog", "two")
    assert two["version"] != one["version"]
    rows = service.list_site_versions(db, user, "blog")
    assert len(rows) == 1 and rows[0]["files"] == 1 and rows[0]["published_at"]
    kept = db.scalar(select(StaticSiteVersion))
    assert b"one" in _index(kept.data)


def test_publishing_the_same_content_again_keeps_nothing_new(db, seeded, flag_on):
    user = seeded["user"]
    _publish(db, user, "blog", "one")
    _publish(db, user, "blog", "two")
    _publish(db, user, "blog", "two")
    assert _versions(db) == 1


def test_only_the_last_three_earlier_versions_are_kept(db, seeded, flag_on):
    user = seeded["user"]
    for n in range(6):
        _publish(db, user, "blog", f"v{n}")
    assert _versions(db) == service.SITE_VERSIONS_KEPT == 3
    site = db.scalar(select(StaticSite).where(StaticSite.name == "blog"))
    kept = [_index(v.data) for v in site.versions]
    assert kept == [b"<h1>v4</h1>", b"<h1>v3</h1>", b"<h1>v2</h1>"]  # newest first; v0 and v1 are gone


def test_rollback_swaps_the_content_and_can_be_undone(db, seeded, flag_on):
    user = seeded["user"]
    _publish(db, user, "blog", "good")
    _publish(db, user, "blog", "broken")
    site = db.scalar(select(StaticSite).where(StaticSite.name == "blog"))
    broken_sha = site.sha256
    version = service.list_site_versions(db, user, "blog")[0]
    service.rollback_site(db, user, "blog", version["id"])
    db.refresh(site)
    assert site.sha256 == version["sha256"] != broken_sha
    assert b"good" in _index(site.blob.data)
    again = service.list_site_versions(db, user, "blog")
    assert len(again) == 1 and again[0]["sha256"] == broken_sha  # what was live is now in the history
    service.rollback_site(db, user, "blog", again[0]["id"])
    db.refresh(site)
    assert site.sha256 == broken_sha
    assert db.scalar(select(func.count(Event.id)).where(Event.action == "site.rollback")) == 2


def test_the_edge_sees_the_rolled_back_bundle(client, db, seeded, flag_on, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "EDGE_SYNC_TOKEN", "edge-test-token")
    user = seeded["user"]
    _publish(db, user, "blog", "good")
    _publish(db, user, "blog", "broken")
    (before,) = client.get("/edge/routes", headers=EDGE).json()["sites"]
    version = service.list_site_versions(db, user, "blog")[0]
    service.rollback_site(db, user, "blog", version["id"])
    (after,) = client.get("/edge/routes", headers=EDGE).json()["sites"]
    # the sha is the edge agent's version key: it changed, so the agent fetches the bundle again
    assert after["sha256"] == version["sha256"] != before["sha256"]
    r = client.get("/edge/sites/blog.zip", headers=EDGE)
    assert r.status_code == 200 and hashlib.sha256(r.content).hexdigest() == after["sha256"]
    assert _index(r.content) == b"<h1>good</h1>"


def test_rest_api_list_and_rollback(client, db, seeded, flag_on):
    user = seeded["user"]
    hdr = _key(db, user)
    _publish(db, user, "blog", "good")
    _publish(db, user, "blog", "broken")
    rows = client.get("/api/v1/sites/blog/versions", headers=hdr).json()
    assert len(rows) == 1 and set(rows[0]) == {"id", "sha256", "files", "size_bytes", "published_at"}
    r = client.post(f"/api/v1/sites/blog/versions/{rows[0]['id']}/actions/rollback", headers=hdr)
    assert r.status_code == 200 and r.json()["name"] == "blog"
    assert client.post("/api/v1/sites/blog/versions/999999/actions/rollback", headers=hdr).status_code == 404
    assert client.get("/api/v1/sites/nope/versions", headers=hdr).status_code == 404


def test_versions_never_cross_accounts(client, db, seeded, flag_on):
    other = User(email="someone-else@example.com")
    db.add(other)
    db.commit()
    _publish(db, other, "theirs", "one")
    _publish(db, other, "theirs", "two")
    their_version = db.scalar(select(StaticSiteVersion.id))
    user = seeded["user"]
    _publish(db, user, "mine", "one")
    _publish(db, user, "mine", "two")
    hdr = _key(db, user)
    assert client.get("/api/v1/sites/theirs/versions", headers=hdr).status_code == 404
    assert (
        client.post(f"/api/v1/sites/theirs/versions/{their_version}/actions/rollback", headers=hdr).status_code == 404
    )
    # nor by pointing my site at their version id
    assert client.post(f"/api/v1/sites/mine/versions/{their_version}/actions/rollback", headers=hdr).status_code == 404
    assert list(service.site_history(db, user)) == ["mine"]
    _login(client, db, user)
    page = client.get("/sites").text
    assert "theirs" not in page and 'id="site-history"' in page
    client.post(f"/sites/theirs/versions/{their_version}/rollback")
    assert db.scalar(select(StaticSite.sha256).where(StaticSite.name == "theirs")) != db.scalar(
        select(StaticSiteVersion.sha256).where(StaticSiteVersion.id == their_version)
    )


def test_console_rollback_and_delete_removes_versions(client, db, seeded, flag_on):
    user = seeded["user"]
    _publish(db, user, "blog", "good")
    _publish(db, user, "blog", "broken")
    _login(client, db, user)
    vid = service.list_site_versions(db, user, "blog")[0]["id"]
    assert f'action="/sites/blog/versions/{vid}/rollback"' in client.get("/sites").text
    r = client.post(f"/sites/blog/versions/{vid}/rollback", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/sites"
    service.delete_site(db, user, "blog")
    assert _versions(db) == 0


def test_mcp_tools(db, seeded, flag_on, monkeypatch):
    from app import mcp_server

    class Tok:
        subject = str(seeded["user"].id)

    monkeypatch.setattr(mcp_server, "get_access_token", lambda: Tok())
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: contextlib.nullcontext(db))
    _publish(db, seeded["user"], "blog", "good")
    _publish(db, seeded["user"], "blog", "broken")
    rows = mcp_server.list_site_versions("blog")
    assert len(rows) == 1
    assert mcp_server.rollback_site("blog", rows[0]["id"])["name"] == "blog"
    assert "error" in mcp_server.rollback_site("blog", 424242)


def test_flag_off_keeps_nothing_and_hides_the_history(client, db, seeded):
    user = seeded["user"]
    hdr = _key(db, user)
    _publish(db, user, "blog", "one")
    _publish(db, user, "blog", "two")
    assert _versions(db) == 0
    assert client.get("/api/v1/sites/blog/versions", headers=hdr).status_code == 404
    assert client.post("/api/v1/sites/blog/versions/1/actions/rollback", headers=hdr).status_code == 404
    _login(client, db, user)
    assert 'id="site-history"' not in client.get("/sites").text
