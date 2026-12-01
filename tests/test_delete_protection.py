"""Delete protection (feature 02): a locked server refuses destroy and rebuild on every path
(service, REST, console, MCP, and the job queue itself as the backstop), only its owner can
change the lock, and unlocking works even after the feature has been switched off."""

import contextlib

import pytest
from sqlalchemy import func, select

from app import security, service, settings_store
from app.api_auth import generate_key
from app.jobs import queue
from app.models import ApiKey, Event, Instance, Job, User


def _inst(db, seeded, user=None, label="web1", vmid=94001, protected=False):
    i = Instance(
        user_id=(user or seeded["user"]).id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label=label,
        hostname=f"{label}.warpyard.test",
        status="running",
        vmid=vmid,
        protected=protected,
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


def _jobs(db):
    return db.scalar(select(func.count(Job.id)))


@pytest.fixture
def flag_on(db):
    settings_store.set(db, "feature_delete_protection", True)
    db.commit()
    yield
    settings_store.reset()


def test_new_servers_start_unlocked(db, seeded):
    i = _inst(db, seeded)
    assert i.protected is False and service.server_json(i)["protected"] is False


@pytest.mark.parametrize("action", ["destroy", "rebuild"])
def test_service_refuses_a_locked_server_and_queues_nothing(db, seeded, flag_on, action):
    i = _inst(db, seeded)
    assert service.set_protection(db, seeded["user"], i.id, True) == {"server_id": i.id, "protected": True}
    with pytest.raises(service.ServiceError) as e:
        service.server_action(db, seeded["user"], i.id, action)
    assert e.value.status == 409 and "delete protection" in e.value.message
    assert _jobs(db) == 0 and db.get(Instance, i.id).status == "running"


def test_other_actions_still_work_on_a_locked_server(db, seeded, flag_on):
    i = _inst(db, seeded, protected=True)
    assert service.server_action(db, seeded["user"], i.id, "reboot")["status"] == "accepted"
    assert db.get(Instance, i.id).protected is True


@pytest.mark.parametrize("job", sorted(queue.PROTECTED_JOB_TYPES))
def test_the_queue_itself_refuses_a_wiping_job_for_a_locked_server(db, seeded, job):
    i = _inst(db, seeded, protected=True)
    with pytest.raises(queue.Protected):
        queue.enqueue(db, job, instance_id=i.id)
    db.rollback()
    assert _jobs(db) == 0
    assert isinstance(queue.Protected("x"), queue.JobConflict)  # existing callers already handle it as a 409
    queue.enqueue(db, "instance.reboot", instance_id=i.id)  # anything else is unaffected


def test_unlocking_restores_delete(db, seeded, flag_on):
    i = _inst(db, seeded, protected=True)
    assert service.set_protection(db, seeded["user"], i.id, False)["protected"] is False
    assert service.server_action(db, seeded["user"], i.id, "destroy")["status"] == "accepted"
    ev = db.scalars(select(Event).where(Event.action == "instance.protection")).all()
    assert [e.detail["enabled"] for e in ev] == [False]


def test_rest_api_lock_then_refuse_then_unlock(client, db, seeded, flag_on):
    i = _inst(db, seeded)
    hdr = _key(db, seeded["user"])
    r = client.put(f"/api/v1/servers/{i.id}/protection", json={"enabled": True}, headers=hdr)
    assert r.status_code == 200 and r.json() == {"server_id": i.id, "protected": True}
    assert client.get(f"/api/v1/servers/{i.id}", headers=hdr).json()["protected"] is True
    for action in ("destroy", "rebuild"):
        r = client.post(f"/api/v1/servers/{i.id}/actions/{action}", headers=hdr)
        assert r.status_code == 409 and "delete protection" in r.json()["detail"]
    assert _jobs(db) == 0
    assert client.put(f"/api/v1/servers/{i.id}/protection", json={"enabled": False}, headers=hdr).status_code == 200
    assert client.post(f"/api/v1/servers/{i.id}/actions/destroy", headers=hdr).status_code in (200, 202)


def test_console_refuses_and_says_why(client, db, seeded, flag_on):
    i = _inst(db, seeded, protected=True)
    _login(client, db, seeded["user"])
    for action in ("destroy", "rebuild"):
        r = client.post(f"/servers/{i.id}/{action}")
        assert r.status_code == 409 and "delete protection" in r.text
    assert _jobs(db) == 0
    page = client.get(f"/servers/{i.id}").text
    assert "Locked" in page and f'action="/servers/{i.id}/protection"' in page
    assert "Delete (locked)" in client.get("/").text
    r = client.post(f"/servers/{i.id}/protection", data={"enabled": ""}, follow_redirects=False)
    assert r.status_code == 303 and "saved=protection" in r.headers["location"]
    assert db.get(Instance, i.id).protected is False


def test_another_account_cannot_see_or_change_the_lock(client, db, seeded, flag_on):
    other = User(email="someone-else@example.com")
    db.add(other)
    db.commit()
    theirs = _inst(db, seeded, user=other, label="theirs", vmid=94002, protected=True)
    hdr = _key(db, seeded["user"])
    assert (
        client.put(f"/api/v1/servers/{theirs.id}/protection", json={"enabled": False}, headers=hdr).status_code == 404
    )
    _login(client, db, seeded["user"])
    client.post(f"/servers/{theirs.id}/protection", data={"enabled": ""})
    assert db.get(Instance, theirs.id).protected is True
    with pytest.raises(service.ServiceError) as e:
        service.set_protection(db, seeded["user"], theirs.id, False)
    assert e.value.status == 404


def test_mcp_tool_locks_and_destroy_is_refused(db, seeded, flag_on, monkeypatch):
    from app import mcp_server

    class Tok:
        subject = str(seeded["user"].id)

    monkeypatch.setattr(mcp_server, "get_access_token", lambda: Tok())
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: contextlib.nullcontext(db))
    i = _inst(db, seeded)
    assert mcp_server.set_delete_protection(i.id, True) == {"server_id": i.id, "protected": True}
    out = mcp_server.server_action(i.id, "destroy")
    assert "delete protection" in out["error"] and _jobs(db) == 0
    assert mcp_server.get_server(i.id)["protected"] is True


def test_flag_off_hides_locking_but_unlocking_still_works(client, db, seeded):
    i = _inst(db, seeded)
    hdr = _key(db, seeded["user"])
    assert client.put(f"/api/v1/servers/{i.id}/protection", json={"enabled": True}, headers=hdr).status_code == 404
    assert db.get(Instance, i.id).protected is False
    _login(client, db, seeded["user"])
    assert "protection-form" not in client.get(f"/servers/{i.id}").text
    # a server locked while the feature was on stays locked, is still refused, and can be unlocked
    i.protected = True
    db.commit()
    assert client.post(f"/api/v1/servers/{i.id}/actions/destroy", headers=hdr).status_code == 409
    assert "protection-form" in client.get(f"/servers/{i.id}").text
    assert client.put(f"/api/v1/servers/{i.id}/protection", json={"enabled": False}, headers=hdr).status_code == 200
    assert db.get(Instance, i.id).protected is False
