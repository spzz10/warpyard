"""Notes and tags on servers (feature 03): validation, the tag filter, escaping, and that
they stay inside the owner's account."""

import contextlib

import pytest

from app import security, service, settings_store
from app.api_auth import generate_key
from app.models import ApiKey, Instance, User


def _inst(db, seeded, user=None, label="web1", vmid=95001, tags=None, notes=None):
    i = Instance(
        user_id=(user or seeded["user"]).id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label=label,
        hostname=f"{label}.warpyard.test",
        status="running",
        vmid=vmid,
        tags=tags or [],
        notes=notes,
    )
    db.add(i)
    db.commit()
    return i


def _key(db, user):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=user.id, name="k", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


@pytest.fixture
def flag_on(db):
    settings_store.set(db, "feature_notes_tags", True)
    db.commit()
    yield
    settings_store.reset()


def test_a_new_server_has_no_notes_and_no_tags(db, seeded):
    j = service.server_json(_inst(db, seeded))
    assert j["notes"] == "" and j["tags"] == []


def test_parse_tags_cleans_and_validates():
    assert service.parse_tags("Prod, client-a  prod,,web") == ["prod", "client-a", "web"]
    assert service.parse_tags(["B", "a", "b"]) == ["b", "a"]
    assert service.parse_tags(None) == [] and service.parse_tags("") == []
    for bad in ("has space!", "-leading", "x" * 25, "<script>", "ünï"):
        with pytest.raises(service.ServiceError) as e:
            service.parse_tags([bad])
        assert e.value.status == 422
    with pytest.raises(service.ServiceError) as e:
        service.parse_tags([f"t{n}" for n in range(9)])
    assert "At most 8" in e.value.message


def test_set_metadata_sets_clears_and_leaves_alone(db, seeded, flag_on):
    i = _inst(db, seeded)
    user = seeded["user"]
    assert service.set_metadata(db, user, i.id, notes=" billing db ", tags="prod, db") == {
        "server_id": i.id,
        "notes": "billing db",
        "tags": ["prod", "db"],
    }
    assert service.set_metadata(db, user, i.id, tags=["staging"])["notes"] == "billing db"  # notes untouched
    assert service.set_metadata(db, user, i.id, notes="")["tags"] == ["staging"]  # tags untouched, notes cleared
    assert db.get(Instance, i.id).notes is None
    assert service.set_metadata(db, user, i.id, tags=[])["tags"] == []
    with pytest.raises(service.ServiceError) as e:
        service.set_metadata(db, user, i.id, notes="x" * 2001)
    assert e.value.status == 422


def test_rest_api_set_and_filter_by_tag(client, db, seeded, flag_on):
    a, b = _inst(db, seeded, label="a", vmid=95002), _inst(db, seeded, label="b", vmid=95003)
    hdr = _key(db, seeded["user"])
    r = client.put(f"/api/v1/servers/{a.id}/metadata", json={"tags": ["prod", "web"], "notes": "front"}, headers=hdr)
    assert r.status_code == 200 and r.json()["tags"] == ["prod", "web"]
    assert client.put(f"/api/v1/servers/{b.id}/metadata", json={"tags": ["staging"]}, headers=hdr).status_code == 200
    assert [s["name"] for s in client.get("/api/v1/servers?tag=prod", headers=hdr).json()] == ["a"]
    assert [s["name"] for s in client.get("/api/v1/servers", headers=hdr).json()] == ["a", "b"]
    assert client.get("/api/v1/servers?tag=nope", headers=hdr).json() == []
    assert client.get(f"/api/v1/servers/{a.id}", headers=hdr).json()["notes"] == "front"
    assert client.put(f"/api/v1/servers/{a.id}/metadata", json={"tags": ["Bad Tag"]}, headers=hdr).status_code == 422


def test_tags_and_notes_stay_inside_the_account(client, db, seeded, flag_on):
    other = User(email="someone-else@example.com")
    db.add(other)
    db.commit()
    theirs = _inst(db, seeded, user=other, label="theirs", vmid=95004, tags=["prod"], notes="their secret plan")
    mine = _inst(db, seeded, label="mine", vmid=95005, tags=["prod"])
    hdr = _key(db, seeded["user"])
    assert [s["name"] for s in client.get("/api/v1/servers?tag=prod", headers=hdr).json()] == ["mine"]
    assert client.put(f"/api/v1/servers/{theirs.id}/metadata", json={"notes": "x"}, headers=hdr).status_code == 404
    assert db.get(Instance, theirs.id).notes == "their secret plan"
    _login(client, db, seeded["user"])
    home = client.get("/").text
    assert "their secret plan" not in home and "theirs" not in home
    assert client.get(f"/servers/{theirs.id}").status_code == 404
    assert client.get(f"/servers/{mine.id}").status_code == 200


def test_console_form_saves_and_the_page_escapes_notes(client, db, seeded, flag_on):
    i = _inst(db, seeded)
    _login(client, db, seeded["user"])
    r = client.post(
        f"/servers/{i.id}/metadata",
        data={"tags": "prod, web", "notes": '<script>alert(1)</script> "quoted"'},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "saved=metadata" in r.headers["location"]
    page = client.get(f"/servers/{i.id}").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert '<span class="wy-tag">prod</span>' in page and 'id="metadata-form"' in page
    home = client.get("/").text
    assert 'data-tags="prod web"' in home and 'id="filter-tag"' in home
    assert '<option value="prod"' in home and '<option value="web"' in home
    r = client.post(f"/servers/{i.id}/metadata", data={"tags": "not ok!"}, follow_redirects=False)
    assert r.status_code == 303 and "perr=" in r.headers["location"]
    assert db.get(Instance, i.id).tags == ["prod", "web"]


def test_mcp_tools_set_and_filter(db, seeded, flag_on, monkeypatch):
    from app import mcp_server

    class Tok:
        subject = str(seeded["user"].id)

    monkeypatch.setattr(mcp_server, "get_access_token", lambda: Tok())
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: contextlib.nullcontext(db))
    a = _inst(db, seeded, label="a", vmid=95006)
    _inst(db, seeded, label="b", vmid=95007)
    assert mcp_server.set_server_metadata(a.id, tags=["prod"])["tags"] == ["prod"]
    assert [s["name"] for s in mcp_server.list_servers(tag="prod")] == ["a"]
    assert len(mcp_server.list_servers()) == 2
    assert "error" in mcp_server.set_server_metadata(a.id, tags=["NOT VALID"])


def test_flag_off_hides_everything_and_keeps_the_data(client, db, seeded):
    i = _inst(db, seeded, tags=["prod"], notes="kept")
    hdr = _key(db, seeded["user"])
    assert client.put(f"/api/v1/servers/{i.id}/metadata", json={"tags": []}, headers=hdr).status_code == 404
    assert db.get(Instance, i.id).tags == ["prod"] and db.get(Instance, i.id).notes == "kept"
    _login(client, db, seeded["user"])
    page, home = client.get(f"/servers/{i.id}").text, client.get("/").text
    assert 'id="metadata-form"' not in page and "wy-tag" not in page
    assert 'id="filter-tag"' not in home and "wy-tag" not in home
