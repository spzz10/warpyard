"""Tunnels + the SSH gateway's view of the control plane (service layer, edge API, REST), and
the gateway's own pure helpers (edge/warpyard-gateway.py is stdlib + asyncssh; asyncssh is
not a control-plane dependency, so the module is loaded with a stub when it is absent)."""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from app import service
from app.api_auth import generate_key
from app.models import ApiKey, EdgeMapping, Instance, IpAddress, SshKey, User

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGtYTestKeyBlobForWarpyardGatewayTests000000000 laptop"
EDGE = {"Authorization": "Bearer edge-test-token"}


@pytest.fixture()
def member(db, seeded):
    db.add(SshKey(user_id=seeded["user"].id, name="laptop", public_key=KEY))
    db.commit()
    return seeded["user"]


def _server(db, seeded, label="web1", ip="10.66.0.77", status="running", user=None):
    i = Instance(
        user_id=(user or seeded["user"]).id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label=label
    )
    i.status = status
    i.hostname = f"{label}.warpyard.test"
    db.add(i)
    db.flush()
    db.add(IpAddress(address=ip, gateway="10.66.0.1", instance_id=i.id))
    db.add(EdgeMapping(instance_id=i.id, protocol="tcp", public_port=2200 + i.id, target_port=22))
    db.commit()
    return i


def test_create_list_delete_tunnel(db, member):
    t = service.create_tunnel(db, member, "MyApp")
    assert t["name"] == "myapp" and t["hostname"] == "myapp.warpyard.test"
    assert t["command"] == "ssh -p 2222 -R 80:localhost:3000 myapp@tunnel.warpyard.test"
    assert [x["name"] for x in service.list_tunnels(db, member)] == ["myapp"]
    assert service.delete_tunnel(db, member, t["id"])["status"] == "deleted"
    assert service.list_tunnels(db, member) == []


def test_tunnel_names_share_the_server_namespace(db, seeded, member):
    _server(db, seeded, label="taken")
    for bad, status in (("taken", 422), ("app", 422), ("tunnel", 422), ("a--b", 422), ("Bad_Name", 422)):
        with pytest.raises(service.ServiceError) as e:
            service.create_tunnel(db, member, bad)
        assert e.value.status == status
    service.create_tunnel(db, member, "mine")
    with pytest.raises(service.ServiceError):  # and a server can't take a tunnel's name
        service.create_server(db, member, "mine", seeded["plan"].slug, seeded["image"].slug)


def test_tunnel_needs_a_key_and_respects_the_cap(db, seeded, member):
    nokey = User(email="nokey@example.com")
    db.add(nokey)
    db.commit()
    with pytest.raises(service.ServiceError) as e:
        service.create_tunnel(db, nokey, "x1")
    assert "SSH key" in e.value.message
    for n in ("t1", "t2", "t3"):
        service.create_tunnel(db, member, n)
    with pytest.raises(service.ServiceError) as e:
        service.create_tunnel(db, member, "t4")
    assert "At most 3" in e.value.message
    ports = {t["id"]: t for t in service.list_tunnels(db, member)}
    assert len(ports) == 3


def test_only_the_owner_deletes(db, seeded, member):
    t = service.create_tunnel(db, member, "mine")
    other = User(email="o@example.com")
    db.add(other)
    db.commit()
    with pytest.raises(service.ServiceError) as e:
        service.delete_tunnel(db, other, t["id"])
    assert e.value.status == 404


def test_gateway_grant_is_own_running_servers_and_tunnels(db, seeded, member):
    _server(db, seeded, "web1", "10.66.0.77")
    _server(db, seeded, "off", "10.66.0.78", status="stopped")
    other = User(email="o@example.com")
    db.add(other)
    db.commit()
    _server(db, seeded, "theirs", "10.66.0.79", user=other)
    service.create_tunnel(db, member, "myapp")
    g = service.gateway_grant(db, KEY.split()[0] + " " + KEY.split()[1])  # comment-less, as the gateway sends it
    assert g["member"] is True
    assert g["servers"] == {"web1": {"upstream": "10.66.0.77:22", "allow": []}}
    assert list(g["tunnels"]) == ["myapp"] and 21000 <= g["tunnels"]["myapp"] < 22000


def test_gateway_grant_refuses_strangers_and_suspended(db, seeded, member):
    assert service.gateway_grant(db, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIStranger") == {"member": False}
    assert service.gateway_grant(db, "garbage") == {"member": False}
    member.status = "suspended"
    db.commit()
    assert service.gateway_grant(db, KEY) == {"member": False}


def test_edge_api_serves_tunnels_and_ssh_auth(client, db, seeded, member, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "EDGE_SYNC_TOKEN", "edge-test-token")
    t = service.create_tunnel(db, member, "myapp")
    assert client.get("/edge/routes").status_code == 401
    state = client.get("/edge/routes", headers=EDGE).json()
    port = state["tunnels"][0]["port"]
    assert state["tunnels"] == [{"name": "myapp", "hostname": "myapp.warpyard.test", "port": port}]
    route = next(r for r in state["http"] if r["hostname"] == "myapp.warpyard.test")
    assert route["upstream"] == f"127.0.0.1:{port}" and route["passthrough"] is False
    assert client.post("/edge/ssh-auth", json={"public_key": KEY}).status_code == 401
    g = client.post("/edge/ssh-auth", json={"public_key": KEY}, headers=EDGE).json()
    assert g["member"] is True and g["tunnels"] == {"myapp": port}
    assert t["id"]


def test_rest_tunnels_and_ssh_jump(client, db, seeded, member):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=member.id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    h = {"Authorization": f"Bearer {full}"}
    r = client.post("/api/v1/tunnels", json={"name": "demo"}, headers=h)
    assert r.status_code == 201 and r.json()["url"] == "https://demo.warpyard.test"
    assert [t["name"] for t in client.get("/api/v1/tunnels", headers=h).json()] == ["demo"]
    assert client.delete(f"/api/v1/tunnels/{r.json()['id']}", headers=h).json()["status"] == "deleted"
    i = _server(db, seeded, "web9", "10.66.0.90")
    assert service.server_json(i)["ssh_jump"] == "ssh -J ssh.warpyard.test:2222 root@web9"


# ── the gateway's pure helpers ──────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def gw():
    if "asyncssh" not in sys.modules:
        try:
            import asyncssh  # noqa: F401
        except ImportError:
            stub = types.ModuleType("asyncssh")
            for name in ("SSHServer", "SSHListener", "SSHTCPSession", "SSHServerConnection"):
                setattr(stub, name, type(name, (), {}))
            stub.Error = Exception
            sys.modules["asyncssh"] = stub
    path = Path(__file__).parent.parent / "edge" / "warpyard-gateway.py"
    spec = importlib.util.spec_from_file_location("warpyard_gateway", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gateway_server_label(gw):
    assert gw.server_label("web1") == "web1"
    assert gw.server_label("Web1.wy") == "web1"
    assert gw.server_label("web1.example.com.") == "web1"
    assert gw.server_label("10.66.0.5") == "" and gw.server_label("a b") == "" and gw.server_label("") == ""


def test_gateway_upstream_must_be_a_private_literal(gw):
    assert gw.parse_upstream("10.66.0.30:22") == ("10.66.0.30", 22)
    for bad in ("8.8.8.8:22", "127.0.0.1:22", "evil.example:22", "10.66.0.30", "10.66.0.30:99999", ""):
        assert gw.parse_upstream(bad) is None


def test_gateway_firewall_list(gw):
    assert gw.ip_allowed("203.0.113.9", []) is True
    assert gw.ip_allowed("203.0.113.9", ["203.0.113.0/24"]) is True
    assert gw.ip_allowed("::ffff:203.0.113.9", ["203.0.113.0/24"]) is True
    assert gw.ip_allowed("198.51.100.1", ["203.0.113.0/24", "bogus"]) is False
    assert gw.ip_allowed("not-an-ip", ["203.0.113.0/24"]) is False


def test_gateway_picks_the_tunnel(gw):
    tunnels = {"myapp": 21001, "other": 21002}
    assert gw.pick_tunnel("myapp", "", tunnels) == "myapp"
    assert gw.pick_tunnel("me", "other", tunnels) == "other"
    assert gw.pick_tunnel("me", "localhost", tunnels) == ""  # ambiguous: two tunnels, no name given
    assert gw.pick_tunnel("me", "", {"solo": 21003}) == "solo"
    assert gw.pick_tunnel("me", "", {}) == ""
