"""Admin People page + /api/v1/admin: gating, suspend/unsuspend semantics, the self-guards,
quota edits, last-sign-in stamping and the audit trail."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app import security, service
from app.api_auth import generate_key
from app.jobs.handlers import HANDLERS
from app.models import ApiKey, Event, Instance, Job, OAuthToken, User

PW = "pw12345678"


def _login(client, db, user, password=PW):
    user.password_hash = security.hash_password(password)
    db.commit()
    return client.post("/login", data={"email": user.email, "password": password}, follow_redirects=False)


@pytest.fixture()
def admin(db):
    u = User(email="admin@warpyard.test", password_hash=security.hash_password(PW), is_admin=True)
    db.add(u)
    db.commit()
    return u


def _server(db, seeded, label, status, vmid=None):
    i = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label=label)
    i.status = status
    i.vmid = vmid
    db.add(i)
    db.commit()
    return i


def _api_key(db, user):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=user.id, name="k", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


# ── gating ──────────────────────────────────────────────────────────────────────
def test_people_page_is_admin_only(client, db, seeded, admin):
    # anonymous → login redirect; member → 404 (the page doesn't exist for them)
    assert client.get("/people", follow_redirects=False).status_code == 303
    _login(client, db, seeded["user"])
    assert client.get("/people").status_code == 404
    assert client.get(f"/people/{admin.id}").status_code == 404
    assert client.post(f"/people/{seeded['user'].id}/suspend").status_code == 404
    assert client.post("/people/platform", data={}).status_code == 404
    # members don't get the nav link either
    assert 'href="/people"' not in client.get("/").text


def test_people_page_lists_everyone(client, db, seeded, admin):
    _server(db, seeded, "web", "running")
    _server(db, seeded, "db", "stopped")
    _login(client, db, admin)
    page = client.get("/people")
    assert page.status_code == 200
    assert seeded["user"].email in page.text and admin.email in page.text
    assert "2 / 2" in page.text  # servers live / max_instances
    assert 'href="/people"' in page.text  # nav link for admins
    detail = client.get(f"/people/{seeded['user'].id}")
    assert detail.status_code == 200
    assert "web" in detail.text and "db" in detail.text and "Suspend account" in detail.text
    # server pages stay owner-only, so another member's servers aren't linked
    assert f"/servers/{db.scalar(select(Instance.id).where(Instance.label == 'web'))}" not in detail.text


def test_admin_api_requires_admin_key(client, db, seeded, admin):
    assert client.get("/api/v1/admin/users", headers=_api_key(db, seeded["user"])).status_code == 403
    r = client.get("/api/v1/admin/users", headers=_api_key(db, admin))
    assert r.status_code == 200
    assert {u["email"] for u in r.json()} == {seeded["user"].email, admin.email}


# ── suspend / unsuspend ─────────────────────────────────────────────────────────
def test_suspend_stops_servers_and_locks_out(client, db, seeded, admin, monkeypatch):
    member = seeded["user"]
    running = _server(db, seeded, "web", "running", vmid=90001)
    stopped = _server(db, seeded, "db", "stopped", vmid=90002)
    resizing = _server(db, seeded, "busy", "resizing", vmid=90003)  # mid-job: left alone
    # the member has a live browser session, an API key and an MCP token
    member_client = client.__class__(client.app, base_url="https://testserver")
    assert _login(member_client, db, member).status_code == 303
    assert member_client.get("/").status_code == 200
    key = _api_key(db, member)
    db.add(
        OAuthToken(
            token=__import__("hashlib").sha256(b"wyt_x").hexdigest(),
            client_id="c",
            user_id=member.id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    db.commit()

    _login(client, db, admin)
    r = client.post(f"/people/{member.id}/suspend", follow_redirects=False)
    assert r.status_code == 303 and "ok=suspended" in r.headers["location"]
    db.expire_all()
    assert member.status == "suspended"
    jobs = {j.instance_id: j for j in db.scalars(select(Job).where(Job.type == "instance.suspend")).all()}
    assert set(jobs) == {running.id, stopped.id}  # the resizing one is skipped, not queued
    assert all(i.suspended_at is not None for i in (running, stopped, resizing))
    ev = db.scalar(select(Event).where(Event.action == "admin.user.suspend"))
    assert ev.user_id == admin.id and ev.detail["target_user_id"] == member.id
    assert sorted(ev.detail["stopped"]) == sorted([running.id, stopped.id])
    assert ev.detail["skipped"] == [{"id": resizing.id, "status": "resizing"}]

    # every auth path rejects the suspended account — nothing to revoke
    assert member_client.get("/", follow_redirects=False).status_code == 303  # session void
    assert client.__class__(client.app).post("/login", data={"email": member.email, "password": PW}).status_code == 401
    assert client.get("/api/v1/servers", headers=key).status_code == 401
    from app import oauth

    assert oauth.user_for_token(db, "wyt_x") is None

    # the worker: running → graceful shutdown → suspended; stopped → suspended, no PVE call
    calls = []

    class Px:
        def __init__(self, role="power"):
            pass

        def vm_status(self, vmid, vt="qemu"):
            return {"status": "running" if vmid == 90001 else "stopped"}

        def shutdown(self, vmid, timeout=60, vt="qemu"):
            calls.append(vmid)
            return "UPID"

    import app.jobs.handlers as handlers

    monkeypatch.setattr(handlers, "ProxmoxClient", Px)
    for j in jobs.values():
        HANDLERS["instance.suspend"](db, j)
    assert calls == [90001]
    assert running.status == "suspended" and stopped.status == "suspended"
    HANDLERS["instance.suspend"](db, jobs[running.id])  # idempotent retry: no second shutdown
    assert calls == [90001]

    # the People page shows it
    assert "Suspended" in client.get(f"/people/{member.id}").text

    # unsuspend: account reopens, servers land in stopped (never auto-started)
    r = client.post(f"/people/{member.id}/unsuspend", follow_redirects=False)
    assert "ok=unsuspended" in r.headers["location"]
    db.expire_all()
    assert member.status == "active"
    assert running.status == "stopped" and stopped.status == "stopped"
    assert resizing.status == "resizing"
    assert all(i.suspended_at is None for i in (running, stopped, resizing))
    assert db.scalar(select(Job).where(Job.type == "instance.start")) is None
    fresh = client.__class__(client.app, base_url="https://testserver")
    r = fresh.post("/login", data={"email": member.email, "password": PW}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/api/v1/servers", headers=key).status_code == 200


def test_unsuspend_withdraws_a_queued_suspend_job(db, seeded, admin):
    member = seeded["user"]
    srv = _server(db, seeded, "web", "running", vmid=90001)
    service.admin_suspend_user(db, admin, member.id)
    assert db.scalar(select(Job).where(Job.type == "instance.suspend", Job.status == "queued")) is not None
    service.admin_unsuspend_user(db, admin, member.id)
    # the job never ran: it must not fire later and suspend a reopened account's server
    assert db.scalar(select(Job).where(Job.type == "instance.suspend")) is None
    assert srv.status == "running" and srv.suspended_at is None


def test_suspend_is_idempotent_and_via_api(client, db, seeded, admin):
    member = seeded["user"]
    hdr = _api_key(db, admin)
    r = client.post(f"/api/v1/admin/users/{member.id}/suspend", headers=hdr)
    assert r.status_code == 200 and r.json()["status"] == "suspended"
    assert client.post(f"/api/v1/admin/users/{member.id}/suspend", headers=hdr).json()["status"] == "suspended"
    assert db.scalar(select(Event).where(Event.action == "admin.user.suspend")) is not None
    assert db.query(Event).filter_by(action="admin.user.suspend").count() == 1  # second call was a no-op
    r = client.post(f"/api/v1/admin/users/{member.id}/unsuspend", headers=hdr)
    assert r.json()["status"] == "active"
    assert client.get("/api/v1/admin/users/999", headers=hdr).status_code == 404


# ── self-guards ─────────────────────────────────────────────────────────────────
def test_admin_cannot_suspend_or_demote_self(client, db, seeded, admin):
    _login(client, db, admin)
    r = client.post(f"/people/{admin.id}/suspend", follow_redirects=False)
    assert "err=" in r.headers["location"]
    db.expire_all()
    assert admin.status == "active"
    r = client.post(f"/people/{admin.id}", data={"max_instances": "15"}, follow_redirects=False)  # is_admin unchecked
    assert "own+admin" in r.headers["location"] or "own%20admin" in r.headers["location"]
    db.expire_all()
    assert admin.is_admin is True
    # the page itself doesn't offer the buttons
    page = client.get(f"/people/{admin.id}").text
    assert "Suspend account" not in page and "can't suspend yourself" in page
    # via the API too
    hdr = _api_key(db, admin)
    assert client.post(f"/api/v1/admin/users/{admin.id}/suspend", headers=hdr).status_code == 409
    assert client.patch(f"/api/v1/admin/users/{admin.id}", json={"is_admin": False}, headers=hdr).status_code == 409
    # promoting someone else (and keeping yourself) is fine
    r = client.patch(f"/api/v1/admin/users/{seeded['user'].id}", json={"is_admin": True}, headers=hdr)
    assert r.status_code == 200 and r.json()["is_admin"] is True


# ── quotas ──────────────────────────────────────────────────────────────────────
def test_quota_edit_persists_and_audits(client, db, seeded, admin):
    member = seeded["user"]
    _login(client, db, admin)
    r = client.post(
        f"/people/{member.id}",
        data={"max_instances": "7", "max_vcpus": "16", "max_disk_gb": "500", "max_invites": "5", "is_admin": ""},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "ok=saved" in r.headers["location"]
    db.expire_all()
    assert (member.max_instances, member.max_vcpus, member.max_disk_gb, member.max_invites) == (7, 16, 500, 5)
    assert member.is_admin is False
    ev = db.scalar(select(Event).where(Event.action == "admin.user.update"))
    assert ev.user_id == admin.id and ev.detail["changes"]["max_instances"] == {"from": 2, "to": 7}
    # a bad value is refused and nothing changes
    r = client.post(f"/people/{member.id}", data={"max_vcpus": "-1"}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    db.expire_all()
    assert member.max_vcpus == 16
    # the quota is what create_server enforces
    member.max_instances = 0
    db.commit()
    with pytest.raises(service.ServiceError, match="Server limit"):
        service.create_server(db, member, "x", seeded["plan"].slug, seeded["image"].slug)


def test_quota_edit_via_api_partial(client, db, seeded, admin):
    hdr = _api_key(db, admin)
    r = client.patch(f"/api/v1/admin/users/{seeded['user'].id}", json={"max_disk_gb": 120}, headers=hdr)
    assert r.status_code == 200
    body = r.json()
    assert body["disk_gb"] == {"used": 0, "max": 120}
    assert body["vcpus"]["max"] == 4  # untouched
    assert body["invites"]["left"] == 2 and body["last_login_at"] is None


# ── last sign-in ────────────────────────────────────────────────────────────────
def test_last_login_stamped_by_web_api_and_oauth(client, db, seeded):
    member = seeded["user"]
    assert member.last_login_at is None
    _login(client, db, member)
    db.expire_all()
    first = member.last_login_at
    assert first is not None
    # API key use within 5 min: no rewrite; older: refreshed
    key = _api_key(db, member)
    client.get("/api/v1/account", headers=key)
    db.expire_all()
    assert member.last_login_at == first
    member.last_login_at = datetime.now(UTC) - timedelta(minutes=10)
    db.commit()
    client.get("/api/v1/account", headers=key)
    db.expire_all()
    assert member.last_login_at.replace(tzinfo=UTC) > datetime.now(UTC) - timedelta(minutes=1)
    # OAuth token use (the MCP verifier path)
    from app import oauth

    member.last_login_at = datetime.now(UTC) - timedelta(minutes=10)
    db.add(
        OAuthToken(
            token=oauth.token_hash("wyt_y"),
            client_id="c",
            user_id=member.id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    db.commit()
    assert oauth.user_for_token(db, "wyt_y") is member
    db.expire_all()
    assert member.last_login_at.replace(tzinfo=UTC) > datetime.now(UTC) - timedelta(minutes=1)
