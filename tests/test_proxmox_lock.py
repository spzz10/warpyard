"""Snapshot verbs vs the PVE config lock: PVE rejects (never queues) a verb while
another task holds the guest lock, and task-spawning verbs return their UPID before
the task releases it. The client must retry a locked rejection and wait out its own
task — the 90020 incident was delete-snapshot + create-snapshot in the same second."""

import app.proxmox as proxmox
from app.proxmox import ProxmoxClient, ProxmoxError


def _client(monkeypatch, responses):
    """A ProxmoxClient wired to canned _req outcomes (exception instances raise)."""
    px = ProxmoxClient.__new__(ProxmoxClient)
    px.node = "pve"
    calls = []

    def fake_req(method, path, **kwargs):
        calls.append((method, path))
        out = responses.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(px, "_req", fake_req)
    monkeypatch.setattr(proxmox.time, "sleep", lambda s: None)
    return px, calls


def test_locked_create_retries_then_waits(monkeypatch):
    px, calls = _client(
        monkeypatch,
        [
            ProxmoxError("POST .../snapshot -> 500: VM is locked (snapshot-delete)"),
            "UPID:pve:1",
            {"status": "running"},
            {"status": "stopped", "exitstatus": "OK"},
        ],
    )
    assert px.snapshot(90020, "snappre-edit-1") == "UPID:pve:1"
    assert calls[-1] == ("GET", "/nodes/pve/tasks/UPID:pve:1/status")


def test_delete_waits_for_its_own_task(monkeypatch):
    px, calls = _client(
        monkeypatch,
        ["UPID:pve:2", {"status": "stopped", "exitstatus": "OK"}],
    )
    px.delete_snapshot(90020, "snappre-edit-1")
    assert ("GET", "/nodes/pve/tasks/UPID:pve:2/status") in calls


def test_non_lock_error_raises_immediately(monkeypatch):
    px, calls = _client(monkeypatch, [ProxmoxError("POST .../snapshot -> 400: invalid snapname")])
    try:
        px.snapshot(90020, "bad name")
        raise AssertionError("should have raised")
    except ProxmoxError:
        pass
    assert len(calls) == 1  # no retries burned on a non-lock failure


def test_persistent_lock_gives_up_with_last_error(monkeypatch):
    px, _ = _client(monkeypatch, [ProxmoxError(f"locked {i} — VM is locked") for i in range(8)])
    try:
        px.delete_snapshot(90020, "snappre-edit-1")
        raise AssertionError("should have raised")
    except ProxmoxError as e:
        assert "is locked" in str(e)


def test_failed_task_surfaces(monkeypatch):
    px, _ = _client(
        monkeypatch,
        ["UPID:pve:3", {"status": "stopped", "exitstatus": "snapshot feature is not available"}],
    )
    try:
        px.snapshot(90020, "s1")
        raise AssertionError("should have raised")
    except ProxmoxError as e:
        assert "failed" in str(e)
