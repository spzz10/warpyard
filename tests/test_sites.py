"""Static sites: bundle validation (app/sites.py), the service rules, REST, the edge API and
the edge agent's own unpack/render (it re-checks everything before writing as root)."""

import hashlib
import importlib.util
import io
import os
import zipfile
from pathlib import Path

import pytest

from app import service, sites
from app.api_auth import generate_key
from app.models import ApiKey, StaticSite, User

EDGE = {"Authorization": "Bearer edge-test-token"}


def _zip(files: dict, *, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = 0o120777 << 16
            z.writestr(info, "/etc/passwd")
    return buf.getvalue()


def _names(packed: bytes) -> list[str]:
    return sorted(zipfile.ZipFile(io.BytesIO(packed)).namelist())


def test_normalize_strips_the_wrapping_folder_and_os_junk():
    packed, sha, total, count = sites.normalize_zip(
        _zip(
            {
                "mysite/index.html": "<h1>hi</h1>",
                "mysite/css/a.css": "b{}",
                "__MACOSX/mysite/._x": "j",
                "mysite/.DS_Store": "j",
            }
        )
    )
    assert _names(packed) == ["css/a.css", "index.html"]
    assert count == 2 and total == len("<h1>hi</h1>") + 3
    assert sha == hashlib.sha256(packed).hexdigest()
    # deterministic: the same content packs to the same bytes whatever the upload looked like
    assert sites.normalize_zip(_zip({"css/a.css": "b{}", "index.html": "<h1>hi</h1>"}))[1] == sha


@pytest.mark.parametrize(
    "files",
    [
        {"index.html": "x", "../evil.html": "x"},
        {"index.html": "x", "/etc/cron.d/x": "x"},
        {"index.html": "x", ".htaccess": "x"},
        {"index.html": "x", "a/.git/config": "x"},
        {"index.html": "x", "we;ird$name.html": "x"},
        {"about.html": "no index"},
    ],
)
def test_normalize_refuses_unsafe_or_incomplete_bundles(files):
    with pytest.raises(sites.SiteError):
        sites.normalize_zip(_zip(files))


def test_normalize_refuses_symlinks_non_zips_and_oversize(monkeypatch):
    from app.config import get_settings

    with pytest.raises(sites.SiteError, match="symbolic link"):
        sites.normalize_zip(_zip({"index.html": "x"}, symlink="passwd"))
    with pytest.raises(sites.SiteError, match="isn't a .zip"):
        sites.normalize_zip(b"<html>not a zip</html>")
    monkeypatch.setattr(get_settings(), "SITE_MAX_BYTES", 1000)
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("index.html", "a" * 50_000)  # tiny on the wire, big unpacked
    assert len(bomb.getvalue()) < 1000
    with pytest.raises(sites.SiteError, match="limit"):
        sites.normalize_zip(bomb.getvalue())
    monkeypatch.setattr(get_settings(), "SITE_MAX_FILES", 2)
    monkeypatch.setattr(get_settings(), "SITE_MAX_BYTES", 10_000)
    with pytest.raises(sites.SiteError, match="Too many files"):
        sites.normalize_files({"index.html": "x", "a.html": "x", "b.html": "x"})


def test_publish_replace_delete(db, seeded):
    u = seeded["user"]
    a = service.publish_site(db, u, "MyBlog", files={"index.html": "<h1>one</h1>"})
    assert a["hostname"] == "myblog.warpyard.test" and a["files"] == 1
    b = service.publish_site(db, u, "myblog", zip_bytes=_zip({"index.html": "<h1>two</h1>", "x.css": "a{}"}))
    assert b["id"] == a["id"] and b["files"] == 2 and b["version"] != a["version"]
    assert [x["name"] for x in service.list_sites(db, u)] == ["myblog"]
    assert service.delete_site(db, u, "myblog") == {"status": "deleted", "name": "myblog"}
    assert db.query(StaticSite).count() == 0


def test_site_names_are_one_namespace_and_capped(db, seeded, monkeypatch):
    from app.config import get_settings

    u = seeded["user"]
    other = User(email="o@example.com")
    db.add(other)
    db.commit()
    service.publish_site(db, u, "mine", files={"index.html": "x"})
    for who, name in ((other, "mine"), (u, "app"), (u, "a--b"), (u, "Bad_Name")):
        with pytest.raises(service.ServiceError) as e:
            service.publish_site(db, who, name, files={"index.html": "x"})
        assert e.value.status == 422
    with pytest.raises(service.ServiceError):  # a server can't take a site's name
        service.create_server(db, u, "mine", seeded["plan"].slug, seeded["image"].slug)
    with pytest.raises(service.ServiceError) as e:
        service.delete_site(db, other, "mine")
    assert e.value.status == 404
    monkeypatch.setattr(get_settings(), "MAX_SITES", 1)
    with pytest.raises(service.ServiceError, match="At most 1"):
        service.publish_site(db, u, "second", files={"index.html": "x"})
    service.publish_site(db, u, "mine", files={"index.html": "y"})  # replacing is not a new site


def test_rest_put_zip_and_json(client, db, seeded):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    h = {"Authorization": f"Bearer {full}"}
    r = client.put(
        "/api/v1/sites/handbook2",
        content=_zip({"index.html": "<p>z</p>"}),
        headers={**h, "Content-Type": "application/zip"},
    )
    assert r.status_code == 200 and r.json()["url"] == "https://handbook2.warpyard.test"
    r = client.put("/api/v1/sites/notes", json={"files": {"index.html": "<p>j</p>", "a/b.html": "x"}}, headers=h)
    assert r.status_code == 200 and r.json()["files"] == 2
    assert client.put("/api/v1/sites/notes", json={"files": {"page.html": "x"}}, headers=h).status_code == 422
    assert "notes" in [x["name"] for x in client.get("/api/v1/sites", headers=h).json()]
    assert client.delete("/api/v1/sites/notes", headers=h).json()["status"] == "deleted"


def test_edge_lists_sites_and_serves_the_bundle(client, db, seeded, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "EDGE_SYNC_TOKEN", "edge-test-token")
    out = service.publish_site(db, seeded["user"], "blog", files={"index.html": "<h1>b</h1>"})
    state = client.get("/edge/routes", headers=EDGE).json()
    (site,) = state["sites"]
    assert (
        site["name"] == "blog"
        and site["hostname"] == "blog.warpyard.test"
        and site["sha256"].startswith(out["version"])
    )
    assert client.get("/edge/sites/blog.zip").status_code == 401
    r = client.get("/edge/sites/blog.zip", headers=EDGE)
    assert r.status_code == 200 and hashlib.sha256(r.content).hexdigest() == site["sha256"]
    assert client.get("/edge/sites/nope.zip", headers=EDGE).status_code == 404


def test_upload_form_publishes(client, db, seeded):
    from tests.test_view_model import _login

    _login(client, db, seeded["user"])
    r = client.post(
        "/sites", data={"name": "formsite"}, files={"bundle": ("s.zip", _zip({"index.html": "x"}), "application/zip")}
    )
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/sites"
    r = client.post("/sites", data={"name": "formsite2"}, files={"bundle": ("s.zip", b"junk", "application/zip")})
    assert r.status_code == 422 and "zip" in r.text
    page = client.get("/sites")
    assert page.status_code == 200 and "formsite.warpyard.test" in page.text and "Tunnels" in page.text


# ── the edge agent's side ───────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def agent():
    path = Path(__file__).parent.parent / "edge" / "warpyard-edge-agent.py"
    spec = importlib.util.spec_from_file_location("warpyard_edge_agent_sites", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_agent_syncs_swaps_and_removes_sites(agent, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "SITES_DIR", str(tmp_path))
    v1, sha1, _, _ = sites.normalize_files({"index.html": "one", "d/p.html": "p"})
    v2, sha2, _, _ = sites.normalize_files({"index.html": "two", "404.html": "mine"})
    bundles = {"blog": v1}
    monkeypatch.setattr(agent, "fetch_site", lambda name: bundles[name])
    site = {"name": "blog", "hostname": "blog.example.com", "sha256": sha1}
    assert agent.sync_sites([site]) == [site]
    cur = tmp_path / "blog.example.com" / "current"
    assert (cur / "index.html").read_text() == "one" and (cur / "d" / "p.html").read_text() == "p"
    assert "404" in (cur / "404.html").read_text()  # default 404 page added
    bundles["blog"] = v2
    site2 = {**site, "sha256": sha2}
    assert agent.sync_sites([site2]) == [site2]
    assert (cur / "index.html").read_text() == "two" and (cur / "404.html").read_text() == "mine"
    assert sorted(os.listdir(tmp_path / "blog.example.com")) == sorted(["current", sha2])  # old version gone
    # a bundle that doesn't match its hash keeps the version already being served
    bundles["blog"] = v1
    assert agent.sync_sites([{**site, "sha256": "0" * 64}]) != []
    assert (cur / "index.html").read_text() == "two"
    assert agent.sync_sites([]) == [] and os.listdir(tmp_path) == []


def test_agent_refuses_hostile_bundles_and_names(agent, tmp_path):
    for bad in ({"../x": "x"}, {"a/../../x": "x"}, {".ssh/authorized_keys": "x"}):
        with pytest.raises(ValueError):
            agent.unpack_site(_zip(bad), str(tmp_path / "out"))
        assert not (tmp_path / "x").exists()
    with pytest.raises(ValueError):
        agent.unpack_site(_zip({"index.html": "x"}, symlink="link"), str(tmp_path / "out2"))
    assert agent.valid_site({"name": "a", "hostname": "a.example.com", "sha256": "a" * 64})
    for bad in (
        {"name": "a", "hostname": "a.example.com/../x", "sha256": "a" * 64},
        {"name": "a", "hostname": "a.example.com", "sha256": "../../etc"},
        {"name": "b", "hostname": "a.example.com", "sha256": "a" * 64},
    ):
        assert not agent.valid_site(bad)


def test_agent_renders_a_file_server_snippet_the_authorizer_can_read(agent):
    snippet = agent.render_site({"name": "blog", "hostname": "blog.example.com", "sha256": "a" * 64})
    first = snippet.splitlines()[0].split()
    assert first[0].startswith("@") and first[1:] == ["host", "blog.example.com"]  # authorizer's line format
    assert "root * /var/lib/warpyard-sites/blog.example.com/current" in snippet and "reverse_proxy" not in snippet
