"""The hypervisor's start-at-boot flag follows the platform's intent: on after a start,
off after a stop/sleep/suspend, corrected by the reconciler when a guest changed power
state outside the platform — and a failure to set it never fails the power job."""

import pytest

import app.jobs.handlers as handlers
from app import reconciler, states
from app.models import Instance, Job
from app.proxmox import ProxmoxError


class FakePx:
    onboot: list = []
    fail = False
    power = "running"

    def __init__(self, role="power"):
        self.role = role

    def start(self, vmid, vt="qemu"):
        pass

    def shutdown(self, vmid, vt="qemu"):
        pass

    def reboot(self, vmid, vt="qemu"):
        pass

    def vm_status(self, vmid, vt="qemu"):
        return {"status": FakePx.power}

    def pool_vmids(self):
        return {90077}

    def set_onboot(self, vmid, on, vt="qemu"):
        assert self.role == "config"  # the power token cannot change guest config
        if FakePx.fail:
            raise ProxmoxError("POST /config -> 500")
        FakePx.onboot.append((vmid, on))


@pytest.fixture()
def px(monkeypatch):
    monkeypatch.setattr(handlers, "ProxmoxClient", FakePx)
    monkeypatch.setattr(FakePx, "onboot", [])
    monkeypatch.setattr(FakePx, "fail", False)
    monkeypatch.setattr(FakePx, "power", "running")
    monkeypatch.setattr(handlers.mailer, "send_server_alert", lambda *a, **k: None)
    monkeypatch.setattr(reconciler.mailer, "send_server_alert", lambda *a, **k: None)
    monkeypatch.setattr(reconciler, "usage_pass", lambda db, px: None)
    return FakePx


def _instance(db, seeded, status):
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label="boot1",
        vmid=90077,
    )
    i.status = status
    db.add(i)
    db.commit()
    return i


def _run(db, verb, i):
    handlers.HANDLERS[verb](db, Job(type=verb, instance_id=i.id))


def test_start_turns_onboot_on(db, seeded, px):
    i = _instance(db, seeded, states.STOPPED)
    _run(db, "instance.start", i)
    assert i.status == states.RUNNING
    assert px.onboot == [(90077, True)]


def test_stop_turns_onboot_off(db, seeded, px):
    i = _instance(db, seeded, states.RUNNING)
    _run(db, "instance.stop", i)
    assert i.status == states.STOPPED
    assert px.onboot == [(90077, False)]


def test_reboot_keeps_onboot_on(db, seeded, px):
    i = _instance(db, seeded, states.RUNNING)
    _run(db, "instance.reboot", i)
    assert px.onboot == [(90077, True)]


def test_sleep_and_wake(db, seeded, px):
    i = _instance(db, seeded, states.RUNNING)
    _run(db, "instance.sleep", i)
    assert i.status == states.SLEEPING
    px.power = "stopped"
    _run(db, "instance.wake", i)
    assert px.onboot == [(90077, False), (90077, True)]


def test_suspend_turns_onboot_off(db, seeded, px):
    i = _instance(db, seeded, states.RUNNING)
    _run(db, "instance.suspend", i)
    assert i.status == states.SUSPENDED
    assert px.onboot == [(90077, False)]


def test_onboot_failure_never_fails_the_power_job(db, seeded, px):
    px.fail = True
    i = _instance(db, seeded, states.STOPPED)
    _run(db, "instance.start", i)
    assert i.status == states.RUNNING
    assert px.onboot == []


def test_reconciler_drift_syncs_onboot(db, seeded, px):
    i = _instance(db, seeded, states.RUNNING)
    px.power = "stopped"  # powered off from inside the guest
    reconciler.reconcile(db, px("config"))
    assert i.status == states.STOPPED
    px.power = "running"  # started outside the platform
    reconciler.reconcile(db, px("config"))
    assert px.onboot == [(90077, False), (90077, True)]
