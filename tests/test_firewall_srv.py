"""Cloud firewall (per-port source allow-lists) and Minecraft SRV records."""

import importlib.util
from pathlib import Path

import pytest

from app import cfdns, service, states
from app.models import EdgeMapping, Image, Instance, IpAddress, SshKey

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFirewallTestKeyBlob0000000000000000000000 laptop"


def _server(db, seeded, label="web1", image=None, status="running"):
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=(image or seeded["image"]).id, label=label
    )
    i.status = status
    i.hostname = f"{label}.warpyard.test"
    db.add(i)
    db.flush()
    db.add(IpAddress(address=f"10.66.0.{100 + i.id}", gateway="10.66.0.1", instance_id=i.id))
    db.add(EdgeMapping(instance_id=i.id, protocol="tcp", public_port=2200 + i.id, target_port=22))
    db.commit()
    return i


def _ssh_map(i):
    return next(m for m in i.edge_mappings if m.target_port == 22)


# ── firewall ────────────────────────────────────────────────────────────────────────
def test_parse_cidrs_normalises_and_refuses():
    assert service.parse_cidrs("203.0.113.7, 198.51.100.9/24  203.0.113.7") == ["198.51.100.0/24", "203.0.113.7/32"]
    assert service.parse_cidrs([]) == [] and service.parse_cidrs("") == []
    for bad in ("not-an-ip", "2001:db8::1", "0.0.0.0/0", "10.0.0.0/4", ";rm -rf /"):
        with pytest.raises(service.ServiceError) as e:
            service.parse_cidrs(bad)
        assert e.value.status == 422
    with pytest.raises(service.ServiceError, match="At most"):
        service.parse_cidrs([f"203.0.113.{n}" for n in range(9)])


def test_set_port_access_reaches_the_edge_and_the_gateway(client, db, seeded, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "EDGE_SYNC_TOKEN", "edge-test-token")
    db.add(SshKey(user_id=seeded["user"].id, name="k", public_key=KEY))
    i = _server(db, seeded)
    m = _ssh_map(i)
    out = service.set_port_access(db, seeded["user"], i.id, m.id, "203.0.113.7")
    assert out["allow_from"] == ["203.0.113.7/32"]
    state = client.get("/edge/routes", headers={"Authorization": "Bearer edge-test-token"}).json()
    (fwd,) = [x for x in state["l4"] if x["public_port"] == m.public_port]
    assert fwd["allow"] == ["203.0.113.7/32"]
    assert service.gateway_grant(db, KEY)["servers"]["web1"]["allow"] == ["203.0.113.7/32"]
    assert service.set_port_access(db, seeded["user"], i.id, m.id, [])["allow_from"] == []  # open again
    with pytest.raises(service.ServiceError) as e:
        service.set_port_access(db, seeded["user"], i.id, 99999, "203.0.113.7")
    assert e.value.status == 404


def test_only_the_owner_sets_access(db, seeded):
    from app.models import User

    i = _server(db, seeded)
    other = User(email="o@example.com")
    db.add(other)
    db.commit()
    with pytest.raises(service.ServiceError):
        service.set_port_access(db, other, i.id, _ssh_map(i).id, "203.0.113.7")


@pytest.fixture()
def agent(tmp_path, monkeypatch):
    path = Path(__file__).parent.parent / "edge" / "warpyard-edge-agent.py"
    spec = importlib.util.spec_from_file_location("warpyard_edge_agent_fw", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = []
    monkeypatch.setattr(mod, "_sh", lambda *a: calls.append(a))
    monkeypatch.setattr(mod, "FW_STATE", str(tmp_path / "fw.json"))
    mod.calls = calls
    return mod


def _ufw(agent):
    out = [" ".join(c[1:]) for c in agent.calls if c[0] == "ufw"]
    agent.calls.clear()
    return out


def test_agent_firewall_rules_follow_the_allow_list(agent):
    want = {"warpyard-fwd-tcp-2241": ("tcp", 2241, "10.66.0.5:22")}
    unit = "warpyard-fwd-tcp-2241"
    agent.sync_firewall(want, {unit: []})  # unknown forward, open: (re)apply the open rule
    assert _ufw(agent) == ["allow 2241/tcp"]
    agent.sync_firewall(want, {unit: []})  # nothing changed: ufw isn't touched
    assert _ufw(agent) == []
    agent.sync_firewall(want, {unit: ["203.0.113.7/32", "198.51.100.0/24"]})  # restrict: add first, then drop open
    assert _ufw(agent) == [
        "allow from 203.0.113.7/32 to any port 2241 proto tcp",
        "allow from 198.51.100.0/24 to any port 2241 proto tcp",
        "delete allow 2241/tcp",
    ]
    agent.sync_firewall(want, {unit: ["203.0.113.7/32"]})  # narrow: only the dropped range goes
    assert _ufw(agent) == [
        "allow from 203.0.113.7/32 to any port 2241 proto tcp",
        "delete allow from 198.51.100.0/24 to any port 2241 proto tcp",
    ]
    agent.sync_firewall(want, {unit: []})  # open again
    assert _ufw(agent) == ["allow 2241/tcp", "delete allow from 203.0.113.7/32 to any port 2241 proto tcp"]
    agent.sync_firewall({}, {}, {unit})  # forward removed
    assert _ufw(agent) == ["delete allow 2241/tcp"]


def test_agent_restricted_forward_with_no_record_loses_the_open_rule(agent):
    unit = "warpyard-fwd-udp-30100"
    agent.sync_firewall({unit: ("udp", 30100, "10.66.0.5:2456")}, {unit: ["203.0.113.7/32"]})
    assert _ufw(agent) == ["allow from 203.0.113.7/32 to any port 30100 proto udp", "delete allow 30100/udp"]


def test_agent_drops_anything_that_is_not_a_cidr(agent):
    assert agent.clean_cidrs(["203.0.113.7", "x; reboot", "0.0.0.0/0", "2001:db8::/32", 5]) == ["203.0.113.7/32"]
    assert agent.clean_cidrs("203.0.113.7") == [] and agent.clean_cidrs(None) == []


# ── Minecraft SRV ───────────────────────────────────────────────────────────────────
class FakeCF:
    def __init__(self):
        self.records, self.n = {}, 0

    def list_srv(self):
        return {k: dict(v) for k, v in self.records.items()}

    def create_srv(self, name, target, port):
        self.n += 1
        self.records[name] = {"id": f"rec{self.n}", "port": port, "target": target}
        return f"rec{self.n}"

    def delete_srv(self, record_id):
        self.records = {k: v for k, v in self.records.items() if v["id"] != record_id}


@pytest.fixture()
def cf(monkeypatch):
    fake = FakeCF()
    for name in ("list_srv", "create_srv", "delete_srv"):
        monkeypatch.setattr(cfdns, name, getattr(fake, name))
    return fake


def _minecraft(db, seeded, label="mc"):
    img = db.query(Image).filter_by(slug="minecraft").first()
    if img is None:
        img = Image(
            slug="minecraft",
            distro="ubuntu",
            version="24.04",
            name="Minecraft",
            template_vmid=9003,
            category="game",
            lgsm_game="mcserver",
            ports="tcp:25565",
        )
        db.add(img)
        db.commit()
    i = _server(db, seeded, label, image=img)
    db.add(EdgeMapping(instance_id=i.id, protocol="tcp", public_port=30000 + i.id * 4, target_port=25565))
    db.commit()
    db.refresh(i)
    return i


def test_srv_created_shown_and_removed(db, seeded, cf):
    plain = _server(db, seeded, "web1")
    mc = _minecraft(db, seeded)
    port = 30000 + mc.id * 4
    assert service.connect_info(mc)["endpoints"][0]["endpoint"] == f"mc.warpyard.test:{port}"
    assert service.srv_work_pending(db) is True
    assert service.sync_srv_records(db) == {"created": 1, "deleted": 0, "kept": 0}
    assert cf.records == {
        "_minecraft._tcp.mc.warpyard.test": {"id": "rec1", "port": port, "target": "mc.warpyard.test"}
    }
    db.refresh(mc)
    first = service.connect_info(mc)["endpoints"][0]
    assert first["endpoint"] == "mc.warpyard.test" and first["port_endpoint"] == f"mc.warpyard.test:{port}"
    assert service.srv_work_pending(db) is False and plain.srv_record_id is None
    assert service.sync_srv_records(db) == {"created": 0, "deleted": 0, "kept": 1}
    mc.status = states.DESTROYED
    db.commit()
    assert service.srv_work_pending(db) is True
    assert service.sync_srv_records(db) == {"created": 0, "deleted": 1, "kept": 0}
    db.refresh(mc)
    assert cf.records == {} and mc.srv_record_id is None


def test_srv_wrong_port_is_replaced_and_foreign_names_are_cleaned(db, seeded, cf):
    mc = _minecraft(db, seeded)
    cf.records["_minecraft._tcp.mc.warpyard.test"] = {"id": "old", "port": 1, "target": "mc.warpyard.test"}
    cf.records["_minecraft._tcp.gone.warpyard.test"] = {"id": "stale", "port": 2, "target": "gone.warpyard.test"}
    assert service.sync_srv_records(db) == {"created": 1, "deleted": 2, "kept": 0}
    assert (
        list(cf.records) == ["_minecraft._tcp.mc.warpyard.test"]
        and cf.records["_minecraft._tcp.mc.warpyard.test"]["port"] != 1
    )
    db.refresh(mc)
    assert mc.srv_record_id == cf.records["_minecraft._tcp.mc.warpyard.test"]["id"]


def test_srv_is_off_without_a_token():
    assert cfdns.enabled() is False
