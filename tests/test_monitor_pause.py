"""Intentional power actions silence the owner's PoppaPing monitor: stop pauses it,
start (or any boot path that reaches running via await_ready) resumes it, and a
PoppaPing failure never fails the power job."""

import pytest

import app.jobs.handlers as handlers
from app import poppaping, states
from app.models import Instance, IpAddress, Job


class FakePx:
    def __init__(self, role="power"):
        self.role = role

    def start(self, vmid, vt="qemu"):
        pass

    def shutdown(self, vmid, vt="qemu"):
        pass

    def reboot(self, vmid, vt="qemu"):
        pass


@pytest.fixture()
def px(monkeypatch):
    monkeypatch.setattr(handlers, "ProxmoxClient", FakePx)


@pytest.fixture()
def calls(monkeypatch):
    out = []
    monkeypatch.setattr(poppaping, "pause_monitor", lambda k, m: out.append(("pause", k, m)))
    monkeypatch.setattr(poppaping, "resume_monitor", lambda k, m: out.append(("resume", k, m)))
    return out


def _monitored(db, seeded, status="running"):
    seeded["user"].poppaping_api_key = "pp_k"
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label="mon1",
        vmid=90042,
        poppaping_monitor_id="mon-1",
    )
    i.status = status
    db.add(i)
    db.commit()
    return i


def test_stop_pauses_monitor(db, seeded, px, calls):
    i = _monitored(db, seeded)
    handlers.HANDLERS["instance.stop"](db, Job(type="instance.stop", instance_id=i.id))
    assert i.status == states.STOPPED
    assert calls == [("pause", "pp_k", "mon-1")]


def test_start_resumes_monitor(db, seeded, px, calls):
    i = _monitored(db, seeded, status="stopped")
    handlers.HANDLERS["instance.start"](db, Job(type="instance.start", instance_id=i.id))
    assert i.status == states.RUNNING
    assert calls == [("resume", "pp_k", "mon-1")]


def test_reboot_leaves_monitor_alone(db, seeded, px, calls):
    i = _monitored(db, seeded)
    handlers.HANDLERS["instance.reboot"](db, Job(type="instance.reboot", instance_id=i.id))
    assert i.status == states.RUNNING
    assert calls == []


def test_no_monitor_no_calls(db, seeded, px, calls):
    i = _monitored(db, seeded)
    i.poppaping_monitor_id = None
    db.commit()
    handlers.HANDLERS["instance.stop"](db, Job(type="instance.stop", instance_id=i.id))
    assert calls == []


def test_poppaping_failure_never_fails_the_power_job(db, seeded, px, monkeypatch):
    i = _monitored(db, seeded)
    monkeypatch.setattr(
        poppaping, "pause_monitor", lambda k, m: (_ for _ in ()).throw(poppaping.PoppaPingError("down"))
    )
    handlers.HANDLERS["instance.stop"](db, Job(type="instance.stop", instance_id=i.id))
    assert i.status == states.STOPPED  # power outcome recorded despite the monitor error


def test_await_ready_resumes_monitor(db, seeded, calls, monkeypatch):
    i = _monitored(db, seeded, status="booting")
    db.add(IpAddress(address="10.66.0.142", gateway="10.66.0.1", instance_id=i.id))
    db.commit()
    monkeypatch.setattr(handlers, "_port_open", lambda ip, port: True)
    handlers.instance_await_ready(db, Job(type="instance.await_ready", instance_id=i.id, payload={}))
    assert i.status == states.RUNNING
    assert calls == [("resume", "pp_k", "mon-1")]
