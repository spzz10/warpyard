"""Read-only API keys (feature 01). A key's scope is enforced by HTTP method in the one auth
dependency every API-key request passes through, so these tests walk the real router: every
route that is not a GET must refuse a read-only key."""

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app import security, settings_store
from app.api_auth import READ_METHODS, generate_key
from app.models import ApiKey, Instance, User
from app.routes import api_v1


def _key(db, user, scope="full"):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=user.id, name=f"{scope} key", prefix=prefix, key_hash=key_hash, scope=scope))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


@pytest.fixture
def flag_on(db):
    settings_store.set(db, "feature_readonly_keys", True)
    db.commit()
    yield
    settings_store.reset()


def _mutating_routes():
    out = []
    for r in api_v1.router.routes:
        if not isinstance(r, APIRoute) or r.path.endswith(
            "/agent/report"
        ):  # that one has its own token, not an API key
            continue
        for m in sorted(r.methods - READ_METHODS):
            out.append((m, r.path))
    return out


def test_the_router_has_mutating_routes_to_check():
    routes = _mutating_routes()
    assert len(routes) >= 35 and ("POST", "/api/v1/servers") in routes


@pytest.mark.parametrize("method,path", _mutating_routes())
def test_read_key_is_refused_on_every_mutating_route(client, db, seeded, method, path):
    hdr = _key(db, seeded["user"], "read")
    url = path.replace("{server_id}", "1").replace("{user_id}", "1").replace("{key_id}", "1")
    url = url.replace("{mapping_id}", "1").replace("{tunnel_id}", "1").replace("{window_id}", "1")
    url = (
        url.replace("{name}", "x")
        .replace("{slug}", "x")
        .replace("{hostname}", "x.example.com")
        .replace("{action}", "stop")
    )
    r = client.request(method, url, headers=hdr, json={})
    assert r.status_code == 403, (method, path, r.status_code, r.text[:120])
    assert "read-only" in r.json()["detail"]


def test_read_key_reads_and_reports_its_scope(client, db, seeded):
    read, full = _key(db, seeded["user"], "read"), _key(db, seeded["user"], "full")
    assert client.get("/api/v1/servers", headers=read).status_code == 200
    assert client.get("/api/v1/plans", headers=read).status_code == 200
    assert client.get("/api/v1/account", headers=read).json()["key_scope"] == "read"
    assert client.get("/api/v1/account", headers=full).json()["key_scope"] == "full"


def test_full_key_still_changes_things_and_nothing_was_created_by_the_read_key(client, db, seeded):
    read, full = _key(db, seeded["user"], "read"), _key(db, seeded["user"], "full")
    body = {
        "name": "laptop",
        "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGxDVrS1h6v5vNkO5uj2NAvp89KJ2CgDQQJtDTdInMHb me",
    }
    assert client.post("/api/v1/account/ssh-keys", headers=read, json=body).status_code == 403
    assert client.get("/api/v1/account/ssh-keys", headers=read).json() == []
    assert client.post("/api/v1/account/ssh-keys", headers=full, json=body).status_code in (200, 201)
    assert len(client.get("/api/v1/account/ssh-keys", headers=read).json()) == 1


def test_read_key_sees_only_its_own_account(client, db, seeded):
    other = User(email="someone-else@example.com")
    db.add(other)
    db.commit()
    db.add(
        Instance(
            user_id=other.id,
            plan_id=seeded["plan"].id,
            image_id=seeded["image"].id,
            label="theirs",
            hostname="theirs.warpyard.test",
            status="running",
            vmid=93001,
        )
    )
    db.commit()
    theirs = db.scalar(select(Instance.id).where(Instance.label == "theirs"))
    hdr = _key(db, seeded["user"], "read")
    assert client.get("/api/v1/servers", headers=hdr).json() == []
    assert client.get(f"/api/v1/servers/{theirs}", headers=hdr).status_code == 404


def test_an_unknown_scope_fails_closed(client, db, seeded):
    hdr = _key(db, seeded["user"], "weird")
    assert client.get("/api/v1/account", headers=hdr).json()["key_scope"] == "read"
    assert client.post("/api/v1/servers", headers=hdr, json={}).status_code == 403


def test_existing_keys_default_to_full(db, seeded):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="old", prefix=prefix, key_hash=key_hash))
    db.commit()
    assert db.scalar(select(ApiKey.scope).where(ApiKey.key_hash == key_hash)) == "full"


def test_flag_off_hides_the_choice_and_refuses_a_read_key(client, db, seeded):
    _login(client, db, seeded["user"])
    assert 'id="keyscope"' not in client.get("/account").text
    r = client.post("/account/api-keys", data={"name": "sneaky", "scope": "read"})
    assert r.status_code == 422
    assert db.scalar(select(ApiKey).where(ApiKey.name == "sneaky")) is None  # not created as a full key either
    assert client.post("/account/api-keys", data={"name": "plain"}).status_code == 200
    assert db.scalar(select(ApiKey.scope).where(ApiKey.name == "plain")) == "full"


def test_flag_on_offers_the_choice_and_creates_a_read_key(client, db, seeded, flag_on):
    _login(client, db, seeded["user"])
    assert 'id="keyscope"' in client.get("/account").text
    r = client.post("/account/api-keys", data={"name": "looker", "scope": "read"})
    assert r.status_code == 200
    assert db.scalar(select(ApiKey.scope).where(ApiKey.name == "looker")) == "read"
    assert "Read-only" in client.get("/account").text
    assert client.post("/account/api-keys", data={"name": "bad", "scope": "admin"}).status_code == 422


def test_admin_can_turn_the_flag_on_through_the_api(client, db, seeded):
    seeded["user"].is_admin = True
    db.commit()
    hdr = _key(db, seeded["user"], "full")
    assert client.get("/api/v1/admin/platform", headers=hdr).json()["feature_readonly_keys"] is False
    r = client.put("/api/v1/admin/platform", headers=hdr, json={"feature_readonly_keys": True})
    assert r.status_code == 200 and r.json()["feature_readonly_keys"] is True
    settings_store.reset()
