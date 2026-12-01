"""Maintenance windows (app/maintenance.py): schedule → active → post-check, and what stands
down while one is active (writes, the reconciler, the sweeps, owner alert mails)."""

from datetime import timedelta

import pytest

from app import mailer, maintenance, reconciler, service, states
from app.models import Instance, Job, MaintenanceWindow, User, utcnow
from app.proxmox import ProxmoxError


class FakePx:
    def __init__(self, status=None, down=False):
        self.status, self.down = status or {}, down

    def vm_status(self, vmid, vt="qemu"):
        if self.down:
            raise ProxmoxError("hypervisor unreachable")
        return {"status": self.status.get(vmid, "running")}

    def pool_vmids(self):
        return set(self.status)

    def set_onboot(self, *a, **k):
        pass


@pytest.fixture()
def admin(db, seeded):
    a = User(email="boss@example.com", is_admin=True)
    db.add(a)
    db.commit()
    return a


@pytest.fixture()
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send_email", lambda to, subject, html, text=None: sent.append((to, subject)) or True)
    return sent


def _server(db, seeded, label, vmid, status="running"):
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label=label, vmid=vmid
    )
    i.status = status
    db.add(i)
    db.commit()
    return i


def _open(db, admin, minutes=30, notify=False, message="Kernel update."):
    w = maintenance.create(db, admin, utcnow() + timedelta(minutes=1), minutes, message, notify)
    maintenance.tick(db, now=utcnow() + timedelta(minutes=2))
    return db.get(MaintenanceWindow, w["id"])


def test_schedule_rules_and_notice_email(db, seeded, admin, mails):
    with pytest.raises(maintenance.MaintenanceError, match="past"):
        maintenance.create(db, admin, utcnow() - timedelta(hours=1), 30, "", False)
    with pytest.raises(maintenance.MaintenanceError, match="between"):
        maintenance.create(db, admin, utcnow() + timedelta(hours=1), 2, "", False)
    w = maintenance.create(db, admin, utcnow() + timedelta(hours=1), 45, "Kernel update.", True)
    assert w["status"] == "scheduled" and w["notified"] is True
    assert {to for to, _ in mails} == {"boss@example.com", seeded["user"].email}
    assert all("maintenance" in subject.lower() for _, subject in mails)
    with pytest.raises(maintenance.MaintenanceError, match="already"):
        maintenance.create(db, admin, utcnow() + timedelta(hours=5), 30, "", False)
    b = maintenance.banner(db)
    assert b["state"] == "upcoming" and b["message"] == "Kernel update."
    assert maintenance.cancel(db, admin, w["id"])["status"] == "cancelled"
    assert maintenance.banner(db) is None


def test_active_window_pauses_writes_and_alerts(db, seeded, admin, mails):
    _server(db, seeded, "web1", 90001)
    w = _open(db, admin)
    assert w.status == "active" and len(w.expected) == 1
    assert maintenance.is_active(db)
    with pytest.raises(service.ServiceError) as e:
        service.create_tunnel(db, seeded["user"], "nope")
    assert (
        e.value.status == 503
        and "Maintenance is in progress" in e.value.message
        and "Kernel update." in e.value.message
    )
    mails.clear()
    assert mailer.send_server_alert("owner@example.com", "web1", "web1.x", "stopped") is False
    assert mails == []


def test_reconciler_stands_down_during_a_window(db, seeded, admin, mails):
    i = _server(db, seeded, "web1", 90001)
    _open(db, admin)
    px = FakePx({90001: "stopped"})  # the host is rebooting: everything reads as stopped
    assert reconciler.reconcile(db, px) == [{"kind": "maintenance-skip"}]
    db.refresh(i)
    assert i.status == states.RUNNING  # not flipped, nobody mailed


def test_post_check_restarts_what_did_not_come_back(db, seeded, admin, mails):
    back = _server(db, seeded, "back", 90001)
    down = _server(db, seeded, "down", 90002)
    was_off = _server(db, seeded, "off", 90003, status="stopped")
    w = _open(db, admin)
    mails.clear()
    px = FakePx({90001: "running", 90002: "stopped", 90003: "stopped"})
    maintenance.tick(db, now=utcnow() + timedelta(hours=1), px=px)
    db.refresh(w)
    assert w.status == "done"
    assert w.report == {"expected": 2, "running": 1, "restarted": ["down"], "skipped": [], "unreachable": False}
    jobs = db.query(Job).all()
    assert [(j.type, j.instance_id) for j in jobs] == [("instance.start", down.id)]
    db.refresh(back), db.refresh(was_off)
    assert back.status == states.RUNNING and was_off.status == states.STOPPED  # it was off before: left off
    assert mails == [("boss@example.com", "Warpyard maintenance finished")]
    assert maintenance.banner(db) is None
    service.require_writable(db)  # writes are back


def test_post_check_waits_for_an_unreachable_host_then_gives_up(db, seeded, admin, mails):
    _server(db, seeded, "web1", 90001)
    w = _open(db, admin)
    maintenance.tick(db, now=utcnow() + timedelta(hours=1), px=FakePx(down=True))
    db.refresh(w)
    assert w.status == "active"  # still waiting; reconciler and alerts stay quiet
    maintenance.tick(db, now=utcnow() + timedelta(hours=8), px=FakePx(down=True))
    db.refresh(w)
    assert w.status == "done" and w.report["unreachable"] is True
    assert db.query(Job).count() == 0


def test_end_now_runs_the_post_check(db, seeded, admin, mails):
    _server(db, seeded, "web1", 90001)
    w = _open(db, admin, minutes=600)
    out = maintenance.cancel(db, admin, w.id, px=FakePx({90001: "running"}))
    assert out["status"] == "done" and out["report"]["running"] == 1


def test_admin_page_and_banner(client, db, seeded, admin):
    from tests.test_view_model import _login

    _login(client, db, admin)
    start = (utcnow() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    r = client.post(
        "/people/maintenance",
        data={"starts_at": start, "minutes": "40", "message": "Disk swap."},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/people?ok=maintenance"
    page = client.get("/people")
    assert "Maintenance windows" in page.text and "Disk swap." in page.text and "Scheduled maintenance:" in page.text
    bad = client.post("/people/maintenance", data={"starts_at": "soon", "minutes": "40"}, follow_redirects=False)
    assert "err=" in bad.headers["location"]
    wid = db.query(MaintenanceWindow).one().id
    assert client.post(f"/people/maintenance/{wid}/cancel", follow_redirects=False).status_code == 303
    assert db.get(MaintenanceWindow, wid).status == "cancelled"


def test_members_cannot_schedule(client, db, seeded):
    from tests.test_view_model import _login

    _login(client, db, seeded["user"])
    r = client.post(
        "/people/maintenance", data={"starts_at": "2030-01-01T00:00", "minutes": "30"}, follow_redirects=False
    )
    assert r.status_code == 404 and db.query(MaintenanceWindow).count() == 0
