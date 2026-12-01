"""The public status page: what the control plane sends (app/statuspage.py) and what the edge
agent's StatusBook makes of it — including when the control plane isn't answering."""

import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import pytest

from app import maintenance, statuspage
from app.models import EdgeMapping, Instance, IpAddress, User, utcnow

NOW = 1_795_000_000.0


@pytest.fixture()
def agent():
    path = Path(__file__).parent.parent / "edge" / "warpyard-edge-agent.py"
    spec = importlib.util.spec_from_file_location("warpyard_edge_agent_status", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _state(doc):
    return {c["id"]: c["state"] for c in doc["components"]}


def test_payload_has_windows_and_canaries_but_no_names(client, db, seeded, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "EDGE_SYNC_TOKEN", "edge-test-token")
    monkeypatch.setattr(statuspage, "hypervisor_ok", lambda: True)
    i = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="secretname")
    i.status = "running"
    db.add(i)
    db.flush()
    db.add(IpAddress(address="10.66.0.50", gateway="10.66.0.1", instance_id=i.id))
    db.add(EdgeMapping(instance_id=i.id, protocol="tcp", public_port=2250, target_port=22))
    admin = User(email="boss@example.com", is_admin=True)
    db.add(admin)
    db.commit()
    maintenance.create(db, admin, utcnow() + timedelta(days=2), 30, "Disk swap.", False)
    status = client.get("/edge/routes", headers={"Authorization": "Bearer edge-test-token"}).json()["status"]
    assert status["hypervisor"] is True and status["canaries"] == ["10.66.0.50:22"]
    (w,) = status["maintenance"]
    assert (
        w["status"] == "scheduled"
        and w["message"] == "Disk swap."
        and set(w) == {"status", "starts_at", "ends_at", "message"}
    )
    assert "secretname" not in json.dumps(status)


def test_all_up_then_control_plane_gone(agent, tmp_path):
    book = agent.StatusBook(str(tmp_path))
    up = lambda host, port, timeout=3.0: True  # noqa: E731
    doc = book.observe(True, {"hypervisor": True, "maintenance": [], "canaries": ["10.66.0.50:22"]}, now=NOW, probe=up)
    assert doc["overall"] == "ok" and set(_state(doc).values()) == {"ok"}
    written = json.loads((tmp_path / "status.json").read_text())
    assert (
        written["updated"] == int(NOW) and "canaries" not in json.dumps(written) and "10.66" not in json.dumps(written)
    )
    # control plane stops answering, hosted servers still reachable over the tunnel
    only_edge = lambda host, port, timeout=3.0: True  # noqa: E731
    doc = book.observe(False, None, now=NOW + 15, probe=only_edge)
    assert _state(doc) == {"servers": "ok", "control": "down", "provisioning": "down", "gateway": "ok"}
    assert doc["overall"] == "degraded"
    # the whole hosting site drops: canaries (remembered from the last good poll) fail too
    dead = lambda host, port, timeout=3.0: host == "127.0.0.1"  # noqa: E731
    doc = book.observe(False, None, now=NOW + 30, probe=dead)
    assert _state(doc)["servers"] == "down" and doc["overall"] == "outage"
    control = next(c for c in doc["components"] if c["id"] == "control")
    assert control["since"] == int(NOW + 15) and control["days"][-1][1] == pytest.approx(33.33, abs=0.01)
    assert len(control["days"]) == 90 and control["days"][0][1] is None


def test_maintenance_window_is_not_an_outage_and_does_not_count(agent, tmp_path):
    book = agent.StatusBook(str(tmp_path))
    dead = lambda host, port, timeout=3.0: False  # noqa: E731
    window = {
        "status": "active",
        "starts_at": "2026-11-18T10:00:00+00:00",
        "ends_at": "2026-11-18T11:00:00+00:00",
        "message": "Reboot.",
    }
    doc = book.observe(
        True, {"hypervisor": False, "maintenance": [window], "canaries": ["10.66.0.50:22"]}, now=NOW, probe=dead
    )
    assert doc["overall"] == "maintenance"
    assert _state(doc) == {
        "servers": "maintenance",
        "control": "ok",
        "provisioning": "maintenance",
        "gateway": "maintenance",
    }
    assert doc["maintenance"] == [window]
    servers = next(c for c in doc["components"] if c["id"] == "servers")
    assert servers["days"][-1][1] is None  # nothing tallied against uptime


def test_scheduled_window_covers_an_unreachable_control_plane_by_the_clock(agent, tmp_path):
    from datetime import UTC, datetime

    book = agent.StatusBook(str(tmp_path))
    start = datetime.fromtimestamp(NOW + 60, UTC).isoformat()
    end = datetime.fromtimestamp(NOW + 1860, UTC).isoformat()
    payload = {
        "hypervisor": True,
        "maintenance": [{"status": "scheduled", "starts_at": start, "ends_at": end, "message": ""}],
        "canaries": [],
    }
    up = lambda host, port, timeout=3.0: True  # noqa: E731
    assert book.observe(True, payload, now=NOW, probe=up)["overall"] == "ok"
    doc = book.observe(False, None, now=NOW + 120, probe=up)  # the host went down for the announced reboot
    assert doc["overall"] == "maintenance" and _state(doc)["control"] == "maintenance"
    doc = book.observe(False, None, now=NOW + 4000, probe=up)  # long after the window: now it's a problem
    assert _state(doc)["control"] == "down"


def test_history_survives_a_restart_and_bad_canaries_are_ignored(agent, tmp_path):
    book = agent.StatusBook(str(tmp_path))
    seen = []
    probe = lambda host, port, timeout=3.0: seen.append(host) or True  # noqa: E731
    book.observe(
        True,
        {"hypervisor": True, "maintenance": [], "canaries": ["8.8.8.8:22", "10.66.0.9:22", "evil; rm:22"]},
        now=NOW,
        probe=probe,
    )
    assert sorted(set(seen)) == ["10.66.0.9", "127.0.0.1"]  # only a private tenant address is ever probed
    again = agent.StatusBook(str(tmp_path))
    assert again.history["control"]  # flushed on first write, loaded back


def test_no_canaries_means_unknown_not_down(agent, tmp_path):
    book = agent.StatusBook(str(tmp_path))
    up = lambda host, port, timeout=3.0: True  # noqa: E731
    doc = book.observe(True, {"hypervisor": None, "maintenance": [], "canaries": []}, now=NOW, probe=up)
    assert _state(doc)["servers"] == "unknown" and _state(doc)["provisioning"] == "unknown" and doc["overall"] == "ok"
