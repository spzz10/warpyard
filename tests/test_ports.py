"""Self-serve port forwards (service layer) + edge exposure + Connect-card isolation."""

import os

import pytest

from app import service
from app.models import EdgeMapping, Instance, IpAddress


def _instance(db, seeded, label="game", ip="10.66.0.160", with_system=True):
    inst = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label=label)
    inst.status = "running"
    inst.hostname = f"{label}.warpyard.test"
    db.add(inst)
    db.flush()
    db.add(IpAddress(address=ip, gateway="10.66.0.1", instance_id=inst.id))
    if with_system:
        db.add(EdgeMapping(instance_id=inst.id, protocol="tcp", public_port=2200 + inst.id, target_port=22))
    db.commit()
    return inst


def test_open_port_allocates_from_user_band(db, seeded):
    inst = _instance(db, seeded)
    out = service.open_port(db, seeded["user"], inst.id, "UDP", "24454")
    assert out["protocol"] == "udp" and out["port"] == 24454
    assert out["source"] == "user"
    assert out["public_port"] == 40000
    assert out["endpoint"] == f"{inst.hostname}:40000"
    # next one gets the next free port
    out2 = service.open_port(db, seeded["user"], inst.id, "tcp", 8080)
    assert out2["public_port"] == 40001


def test_list_ports_shows_system_and_user(db, seeded):
    inst = _instance(db, seeded)
    service.open_port(db, seeded["user"], inst.id, "udp", 19132)
    rows = service.list_ports(db, seeded["user"], inst.id)
    assert [(r["source"], r["port"]) for r in rows] == [("system", 22), ("user", 19132)]


def test_reject_bad_proto_and_port(db, seeded):
    inst = _instance(db, seeded)
    for proto, port in (("icmp", 80), ("tcp", 0), ("tcp", 70000), ("udp", "junk")):
        with pytest.raises(service.ServiceError) as e:
            service.open_port(db, seeded["user"], inst.id, proto, port)
        assert e.value.status == 422


def test_reject_blocked_and_duplicate_targets(db, seeded):
    inst = _instance(db, seeded)
    for blocked in (22, 25):
        with pytest.raises(service.ServiceError) as e:
            service.open_port(db, seeded["user"], inst.id, "tcp", blocked)
        assert e.value.status == 422
    service.open_port(db, seeded["user"], inst.id, "udp", 5000)
    with pytest.raises(service.ServiceError) as e:
        service.open_port(db, seeded["user"], inst.id, "udp", 5000)
    assert e.value.status == 409
    # same port, other protocol is fine
    service.open_port(db, seeded["user"], inst.id, "tcp", 5000)


def test_cap_per_instance(db, seeded):
    inst = _instance(db, seeded)
    for n in range(4):
        service.open_port(db, seeded["user"], inst.id, "tcp", 6000 + n)
    with pytest.raises(service.ServiceError) as e:
        service.open_port(db, seeded["user"], inst.id, "tcp", 6999)
    assert e.value.status == 422


def test_close_port_user_only(db, seeded):
    inst = _instance(db, seeded)
    out = service.open_port(db, seeded["user"], inst.id, "udp", 7777)
    assert service.close_port(db, seeded["user"], inst.id, out["id"])["status"] == "closed"
    # system SSH forward is not closable
    ssh_id = next(r["id"] for r in service.list_ports(db, seeded["user"], inst.id) if r["source"] == "system")
    with pytest.raises(service.ServiceError) as e:
        service.close_port(db, seeded["user"], inst.id, ssh_id)
    assert e.value.status == 404


def test_ownership_enforced(db, seeded):
    from app.models import User

    inst = _instance(db, seeded)
    other = User(email="other@example.com", max_instances=2, max_vcpus=4, max_disk_gb=80)
    db.add(other)
    db.commit()
    with pytest.raises(service.ServiceError) as e:
        service.open_port(db, other, inst.id, "tcp", 9000)
    assert e.value.status == 404


def test_user_ports_stay_out_of_connect_info(db, seeded):
    inst = _instance(db, seeded)
    db.add(EdgeMapping(instance_id=inst.id, protocol="tcp", public_port=30100, target_port=25565))
    db.commit()
    service.open_port(db, seeded["user"], inst.id, "udp", 24454)
    connect = service.connect_info(inst)
    assert [e["internal_port"] for e in connect["endpoints"]] == [25565]


def test_edge_routes_expose_user_ports(client, db, seeded):
    os.environ["EDGE_SYNC_TOKEN"] = "t0ken"
    from app.config import get_settings

    get_settings.cache_clear()
    inst = _instance(db, seeded)
    service.open_port(db, seeded["user"], inst.id, "udp", 34197)
    r = client.get("/edge/routes", headers={"Authorization": "Bearer t0ken"})
    assert r.status_code == 200
    l4 = r.json()["l4"]
    assert {"protocol": "udp", "public_port": 40000, "upstream": "10.66.0.160:34197", "allow": []} in l4
    os.environ["EDGE_SYNC_TOKEN"] = ""
    get_settings.cache_clear()


def test_exact_public_port_lets_tcp_and_udp_share_a_number_on_one_server(db, seeded):
    """Satisfactory / 7 Days to Die: TCP and UDP on the same number, public == VM port."""
    inst = _instance(db, seeded)
    other = _instance(db, seeded, label="other", ip="10.66.0.161")
    a = service.open_port(db, seeded["user"], inst.id, "udp", 40007, public_port=40007)
    b = service.open_port(db, seeded["user"], inst.id, "tcp", 40007, public_port=40007)
    assert (a["public_port"], b["public_port"]) == (40007, 40007)
    assert (a["port"], b["port"]) == (40007, 40007)
    with pytest.raises(service.ServiceError) as e:  # same protocol: taken
        service.open_port(db, seeded["user"], inst.id, "udp", 9999, public_port=40007)
    assert e.value.status == 409
    with pytest.raises(service.ServiceError) as e:  # another server never shares a number
        service.open_port(db, seeded["user"], other.id, "tcp", 9998, public_port=40007)
    assert e.value.status == 409
    for bad in (39999, 50000, "x"):
        with pytest.raises(service.ServiceError) as e:
            service.open_port(db, seeded["user"], inst.id, "tcp", 9997, public_port=bad)
        assert e.value.status == 422
    # the default allocator still hands out numbers no protocol uses
    c = service.open_port(db, seeded["user"], other.id, "tcp", 8080)
    assert c["public_port"] not in (40007,)
