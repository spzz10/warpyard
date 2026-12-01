"""Automatic safety snapshots (docs/SNAPSHOTS.md): the worker takes a disk-only
wy-auto-<action>-<stamp> snapshot before resize / restore / scheduled restart, never for
rollback (ZFS newest-snapshot rule) or rebuild (guest is recreated); a failed one never
blocks the action; retention keeps the newest N automatic ones and never touches the
user's; per-server opt-out; listings flag them; REST + MCP toggles."""

import re
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

import app.jobs.handlers as handlers
import app.proxmox as proxmox_mod
from app import gamequery, service
from app.api_auth import generate_key
from app.config import get_settings
from app.models import ApiKey, Event, Instance, Job
from app.proxmox import ProxmoxError

AUTO_RE = re.compile(r"^wy-auto-(resize|restore|restart)-\d{8}-\d{4}$")


def _inst(db, seeded, **kw):
    kw.setdefault("vmid", 90001)
    i = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="s", **kw)
    i.status = "running"
    db.add(i)
    db.commit()
    return i


class FakePx:
    """Stand-in ProxmoxClient for every role; keeps a live snapshot table so retention and
    rollback pruning are observable. `fail_snapshot` makes creation raise like PVE would."""

    calls: list = []
    snaps: list = []
    fail_snapshot: Exception | None = None

    def __init__(self, role="config"):
        self.role = role

    def _rec(self, _call, **kw):
        FakePx.calls.append((_call, kw))
        return "UPID:fake"

    def vm_status(self, vmid, vt="qemu"):
        return {"status": "running"}

    def task_status(self, upid):
        return {"status": "stopped", "exitstatus": "OK"}

    def stop(self, vmid, vt="qemu"):
        return self._rec("stop", vmid=vmid, vt=vt)

    def start(self, vmid, vt="qemu"):
        return self._rec("start", vmid=vmid, vt=vt)

    def reboot(self, vmid, vt="qemu"):
        return self._rec("reboot", vmid=vmid, vt=vt)

    def set_resources(self, vmid, vcpus, memory_mb, vt="qemu"):
        return self._rec("set_resources", vmid=vmid, vt=vt)

    def set_nic(self, *a, **kw):
        return self._rec("set_nic", **kw)

    def set_config(self, vmid, vt="qemu", **kw):
        return self._rec("set_config", vmid=vmid, vt=vt, **kw)

    def resize_disk(self, vmid, disk, size_gb, vt="qemu"):
        return self._rec("resize_disk", vmid=vmid, disk=disk, vt=vt)

    def apply_ipfilter(self, *a, **kw):
        return self._rec("apply_ipfilter", **kw)

    def restore_backup(self, vmid, archive):
        return self._rec("restore_backup", vmid=vmid, archive=archive)

    def restore_ct(self, vmid, archive, storage):
        return self._rec("restore_ct", vmid=vmid, archive=archive)

    def rollback(self, vmid, name, vt="qemu"):
        return self._rec("rollback", vmid=vmid, name=name, vt=vt)

    # snapshots
    def list_snapshots(self, vmid, vt="qemu"):
        return [dict(s) for s in FakePx.snaps] + [{"name": "current"}]

    def snapshot(self, vmid, name, description="", vt="qemu"):
        if FakePx.fail_snapshot:
            raise FakePx.fail_snapshot
        FakePx.snaps.append({"name": name, "description": description})  # ordering falls back to the stamp
        return self._rec("snapshot", vmid=vmid, name=name, description=description, vt=vt)

    def delete_snapshot(self, vmid, name, vt="qemu"):
        FakePx.snaps = [s for s in FakePx.snaps if s["name"] != name]
        return self._rec("delete_snapshot", vmid=vmid, name=name, vt=vt)


@pytest.fixture()
def px(monkeypatch):
    FakePx.calls, FakePx.snaps, FakePx.fail_snapshot = [], [], None
    monkeypatch.setattr(handlers, "ProxmoxClient", FakePx)
    monkeypatch.setattr(proxmox_mod, "ProxmoxClient", FakePx)
    return FakePx


def _names(px, call):
    return [kw for n, kw in px.calls if n == call]


def _order(px):
    return [n for n, _ in px.calls]


def _resize(db, seeded, inst):
    job = Job(type="instance.resize", instance_id=inst.id, payload={"plan_id": seeded["big_plan"].id})
    db.add(job)
    db.commit()
    handlers.instance_resize(db, job)
    return job


def _auto_events(db, status=None):
    q = select(Event).where(Event.action == "instance.auto_snapshot")
    if status:
        q = q.where(Event.status == status)
    return db.scalars(q).all()


# ── each action path ──
def test_resize_snapshots_after_stop_before_config(db, seeded, px):
    inst = _inst(db, seeded)
    _resize(db, seeded, inst)
    (snap,) = _names(px, "snapshot")
    assert AUTO_RE.match(snap["name"]) and snap["name"].startswith("wy-auto-resize-")
    assert snap["description"] == "Warpyard automatic snapshot before resize" and snap["vt"] == "qemu"
    order = _order(px)
    assert order.index("stop") < order.index("snapshot") < order.index("set_resources")
    assert inst.plan_id == seeded["big_plan"].id and inst.status == "booting"
    (ev,) = _auto_events(db, "succeeded")
    assert ev.detail == {"before": "resize", "snapshot": snap["name"]}


def test_lxc_passes_virt_through(db, seeded, px):
    inst = _inst(db, seeded, virt="lxc")
    _resize(db, seeded, inst)
    (snap,) = _names(px, "snapshot")
    assert snap["vt"] == "lxc" and snap["name"].startswith("wy-auto-resize-")


def test_restore_backup_snapshots_before_restore(db, seeded, px):
    inst = _inst(db, seeded)
    job = Job(type="instance.restore_backup", instance_id=inst.id, payload={"volid": "pbs:backup/vm/90001/2026"})
    db.add(job)
    db.commit()
    handlers.instance_restore_backup(db, job)
    (snap,) = _names(px, "snapshot")
    assert snap["name"].startswith("wy-auto-restore-")
    order = _order(px)
    assert order.index("stop") < order.index("snapshot") < order.index("restore_backup")


def test_scheduled_restart_snapshots_user_reboot_does_not(db, seeded, px, monkeypatch):
    inst = _inst(db, seeded, restart_enabled=True, restart_at="09:00")
    monkeypatch.setattr(service, "utcnow", lambda: datetime(2026, 7, 13, 9, 30, tzinfo=UTC))
    monkeypatch.setattr(gamequery, "players_for_slug", lambda *a: None)
    assert service.schedule_due_restarts(db) == 1
    job = db.scalar(select(Job).where(Job.type == "instance.reboot"))
    assert job.payload == {"via": "schedule"}
    handlers.HANDLERS["instance.reboot"](db, job)
    (snap,) = _names(px, "snapshot")
    assert snap["name"].startswith("wy-auto-restart-")
    assert _order(px).index("snapshot") < _order(px).index("reboot")

    # a user-initiated reboot carries no via=schedule and takes nothing
    px.calls.clear()
    inst.status = "running"
    plain = Job(type="instance.reboot", instance_id=inst.id)
    db.add(plain)
    db.commit()
    handlers.HANDLERS["instance.reboot"](db, plain)
    assert not _names(px, "snapshot") and _names(px, "reboot")


def test_rollback_takes_none_and_drops_only_newer_auto(db, seeded, px):
    """No pre-rollback snapshot (it would be the newest and block the ZFS rollback); our
    automatic snapshots newer than the target go, older ones and the user's stay."""
    inst = _inst(db, seeded)
    px.snaps[:] = [
        {"name": "wy-auto-restart-20260101-0100", "snaptime": 50},
        {"name": "snaptarget", "snaptime": 100},
        {"name": "snapmine-newer", "snaptime": 150},  # user's — never ours to delete
        {"name": "wy-auto-resize-20260102-0100", "snaptime": 200},
    ]
    job = Job(type="instance.rollback", instance_id=inst.id, payload={"snapshot": "snaptarget"})
    db.add(job)
    db.commit()
    handlers.instance_rollback(db, job)
    assert not _names(px, "snapshot")
    assert [kw["name"] for kw in _names(px, "delete_snapshot")] == ["wy-auto-resize-20260102-0100"]
    assert _order(px).index("delete_snapshot") < _order(px).index("rollback")
    assert {s["name"] for s in px.snaps} == {"wy-auto-restart-20260101-0100", "snaptarget", "snapmine-newer"}


def test_rebuild_takes_no_snapshot(db, seeded, px, monkeypatch):
    monkeypatch.setattr(handlers, "_provision_guest", lambda *a, **kw: None)
    px.delete = lambda self, vmid, vt="qemu": self._rec("delete", vmid=vmid, vt=vt)
    inst = _inst(db, seeded)
    job = Job(type="instance.rebuild", instance_id=inst.id)
    db.add(job)
    db.commit()
    handlers.instance_rebuild(db, job)
    assert _names(px, "delete") and not _names(px, "snapshot")


# ── best-effort ──
def test_failed_snapshot_does_not_block_action(db, seeded, px):
    px.fail_snapshot = ProxmoxError("task UPID failed: snapshot feature is not available")
    inst = _inst(db, seeded)
    _resize(db, seeded, inst)
    assert _names(px, "set_resources") and inst.plan_id == seeded["big_plan"].id
    (ev,) = _auto_events(db, "failed")
    assert ev.detail["error"].startswith("auto_snapshot failed:") and "not available" in ev.detail["error"]
    assert not _auto_events(db, "succeeded")


def test_retry_in_same_minute_does_not_duplicate(db, seeded, px):
    inst = _inst(db, seeded)
    _resize(db, seeded, inst)
    inst.status = "running"
    db.commit()
    _resize(db, seeded, inst)  # same minute (test runtime) -> name already exists -> reused
    assert len(_names(px, "snapshot")) == 1 and len(_auto_events(db, "succeeded")) == 2


# ── retention ──
def test_retention_keeps_newest_n_auto_never_user(db, seeded, px):
    inst = _inst(db, seeded)
    px.snaps[:] = [
        {"name": "snapbefore-mods", "snaptime": 100},
        {"name": "wy-auto-resize-20260101-0100", "snaptime": 200},
        {"name": "wy-auto-restart-20260102-0100", "snaptime": 300},
        {"name": "wy-auto-restore-20260103-0100", "snaptime": 400},
    ]
    _resize(db, seeded, inst)
    kept = {s["name"] for s in px.snaps}
    assert "snapbefore-mods" in kept
    assert len([n for n in kept if n.startswith("wy-auto-")]) == get_settings().AUTO_SNAPSHOT_KEEP == 3
    # 4 automatic after this one -> exactly the oldest goes
    assert [kw["name"] for kw in _names(px, "delete_snapshot")] == ["wy-auto-resize-20260101-0100"]


def test_retention_honours_setting_and_name_stamp_ordering(db, seeded, px, monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTO_SNAPSHOT_KEEP", 1)
    inst = _inst(db, seeded)
    # no snaptime from PVE -> order falls back to the stamp in the name
    px.snaps[:] = [{"name": "wy-auto-restart-20260102-0100"}, {"name": "wy-auto-resize-20260101-0100"}]
    _resize(db, seeded, inst)
    assert [s["name"] for s in px.snaps if s["name"].startswith("wy-auto-")] == [_names(px, "snapshot")[0]["name"]]


def test_prune_failure_is_recorded_not_raised(db, seeded, px, monkeypatch):
    inst = _inst(db, seeded)
    px.snaps[:] = [{"name": f"wy-auto-resize-2026010{i}-0100", "snaptime": i} for i in range(1, 5)]

    def boom(self, vmid, name, vt="qemu"):
        raise ProxmoxError("VM is locked (backup)")

    monkeypatch.setattr(FakePx, "delete_snapshot", boom)
    _resize(db, seeded, inst)
    assert inst.plan_id == seeded["big_plan"].id
    assert any("prune failed" in e.detail.get("error", "") for e in _auto_events(db, "failed"))


# ── opt-out ──
def test_opt_out_skips_snapshot(db, seeded, px):
    inst = _inst(db, seeded, auto_snapshots=False)
    _resize(db, seeded, inst)
    assert not _names(px, "snapshot") and _names(px, "set_resources")
    assert not _auto_events(db)


def test_default_is_on(db, seeded):
    assert _inst(db, seeded).auto_snapshots is True


# ── service / listing ──
def test_list_snapshots_flags_auto(db, seeded, px):
    inst = _inst(db, seeded)
    px.snaps[:] = [{"name": "snapmine", "description": "via Warpyard"}, {"name": "wy-auto-resize-20260101-0100"}]
    out = service.list_snapshots(db, seeded["user"], inst.id)
    assert out == [
        {"name": "snapmine", "description": "via Warpyard", "auto": False},
        {"name": "wy-auto-resize-20260101-0100", "description": "", "auto": True},
    ]
    # auto snapshots delete / roll back like any other
    service.delete_snapshot(db, seeded["user"], inst.id, "wy-auto-resize-20260101-0100")
    assert _names(px, "delete_snapshot")[0]["name"] == "wy-auto-resize-20260101-0100"


def test_rollback_refuses_newer_user_snapshot_but_not_newer_auto(db, seeded, px):
    inst = _inst(db, seeded)
    px.snaps[:] = [
        {"name": "snaptarget", "snaptime": 100},
        {"name": "wy-auto-resize-20260102-0100", "snaptime": 200},
    ]
    assert service.rollback_snapshot(db, seeded["user"], inst.id, "snaptarget")["status"] == "accepted"
    db.delete(db.scalar(select(Job).where(Job.type == "instance.rollback")))
    inst.status = "running"
    db.commit()
    px.snaps.append({"name": "snaplater", "snaptime": 300})
    with pytest.raises(service.ServiceError) as e:
        service.rollback_snapshot(db, seeded["user"], inst.id, "snaptarget")
    assert e.value.status == 409 and "snaplater" in e.value.message


def test_set_auto_snapshots_and_server_json(db, seeded):
    inst = _inst(db, seeded)
    assert service.server_json(inst)["auto_snapshots"] is True
    out = service.set_auto_snapshots(db, seeded["user"], inst.id, False)
    assert out == {"server_id": inst.id, "auto_snapshots": False}
    assert inst.auto_snapshots is False and service.server_json(inst)["auto_snapshots"] is False


# ── REST + MCP + web surface ──
@pytest.fixture()
def api_hdr(db, seeded):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


def test_rest_auto_snapshots_toggle_and_listing(client, db, seeded, px, api_hdr):
    inst = _inst(db, seeded)
    px.snaps[:] = [{"name": "wy-auto-restart-20260101-0100"}]
    r = client.get(f"/api/v1/servers/{inst.id}/snapshots", headers=api_hdr)
    assert r.status_code == 200 and r.json()[0]["auto"] is True
    r = client.put(f"/api/v1/servers/{inst.id}/auto-snapshots", json={"enabled": False}, headers=api_hdr)
    assert r.status_code == 200 and r.json() == {"server_id": inst.id, "auto_snapshots": False}
    r = client.get(f"/api/v1/servers/{inst.id}", headers=api_hdr)
    assert r.status_code == 200 and r.json()["auto_snapshots"] is False
    assert client.put("/api/v1/servers/999/auto-snapshots", json={"enabled": True}, headers=api_hdr).status_code == 404


def test_mcp_set_auto_snapshots(db, seeded, monkeypatch):
    import contextlib

    from app import mcp_server

    inst = _inst(db, seeded)

    class Tok:
        subject = str(seeded["user"].id)

    monkeypatch.setattr(mcp_server, "get_access_token", lambda: Tok())
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: contextlib.nullcontext(db))
    assert mcp_server.set_auto_snapshots(inst.id, False) == {"server_id": inst.id, "auto_snapshots": False}
    assert mcp_server.set_auto_snapshots(inst.id, True)["auto_snapshots"] is True


def test_web_toggle_and_automatic_label(client, db, seeded, px):
    from app import security

    seeded["user"].password_hash = security.hash_password("warpyard")
    db.commit()
    inst = _inst(db, seeded)
    px.snaps[:] = [{"name": "wy-auto-resize-20260101-0100", "description": "Warpyard automatic snapshot before resize"}]
    client.post("/login", data={"email": seeded["user"].email, "password": "warpyard"})
    r = client.get(f"/servers/{inst.id}")
    assert r.status_code == 200 and "Automatic</span>" in r.text and 'name="enabled" checked' in r.text
    r = client.post(f"/servers/{inst.id}/auto-snapshots", data={}, follow_redirects=False)  # unchecked box
    assert r.status_code == 303 and r.headers["location"].endswith("#snapshots")
    db.refresh(inst)
    assert inst.auto_snapshots is False
