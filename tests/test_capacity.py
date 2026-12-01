"""Host-aware admission control (app/capacity.py): committed plan sums vs node totals with
the overcommit/reserve knobs, the 60s cache, fail-open on an unreachable hypervisor, and
the create/resize gates + the create page's capacity line."""

import pytest
from sqlalchemy import select

from app import capacity, security, service
from app.config import get_settings
from app.models import Instance, Job, Plan
from app.proxmox import ProxmoxError

# a 16-core, 128 GB node: with the defaults (RAM 1.0x, vCPU 3x, 48 GB reserve) that's
# 48 vCPU and 80 GB (81920 MB) to hand out
NODE = {"cpuinfo": {"cpus": 16, "sockets": 1, "model": "x"}, "memory": {"total": 128 * 1024**3, "used": 1}}


GB = 1024**3


class Px:
    calls = 0
    status = NODE
    fail = False
    storage = [{"storage": "vmpool", "total": 1000 * GB, "used": 100 * GB}]

    def __init__(self, role="power"):
        assert role == "power"

    def node_status(self):
        Px.calls += 1
        if Px.fail:
            raise ProxmoxError("boom")
        return Px.status

    def node_storage(self):
        return Px.storage


@pytest.fixture()
def px(monkeypatch):
    Px.calls, Px.status, Px.fail = 0, NODE, False
    Px.storage = [{"storage": "vmpool", "total": 1000 * GB, "used": 100 * GB}]
    monkeypatch.setattr(capacity, "ProxmoxClient", Px)
    capacity.reset()
    return Px


def _server(db, seeded, plan, status="running", label="s"):
    i = Instance(user_id=seeded["user"].id, plan_id=plan.id, image_id=seeded["image"].id, label=label)
    i.status = status
    db.add(i)
    db.commit()
    return i


def test_totals_and_committed(db, seeded, px):
    assert capacity.host_totals() == {"vcpus": 16, "memory_mb": 128 * 1024, "pool_total_gb": 1000, "pool_used_gb": 100}
    assert capacity.committed(db) == {"vcpus": 0, "memory_mb": 0}
    _server(db, seeded, seeded["plan"])  # 1 vCPU / 1 GB
    _server(db, seeded, seeded["big_plan"], status="stopped", label="t")  # 4 / 8 GB — stopped still counts
    _server(db, seeded, seeded["big_plan"], status="destroyed", label="u")  # terminal: doesn't
    assert capacity.committed(db) == {"vcpus": 5, "memory_mb": 9216}
    avail = capacity.available(db)
    assert avail["usable_vcpus"] == 48 and avail["usable_memory_mb"] == 81920
    assert avail["vcpus"] == 43 and avail["memory_mb"] == 81920 - 9216
    # excluding one instance (a resize releases its current plan)
    mine = db.scalar(select(Instance).where(Instance.label == "s"))
    assert capacity.committed(db, exclude_instance_id=mine.id) == {"vcpus": 4, "memory_mb": 8192}


def test_node_read_is_cached(db, px):
    capacity.host_totals()
    capacity.host_totals()
    capacity.available(db)
    assert px.calls == 1
    capacity.reset()
    capacity.host_totals()
    assert px.calls == 2


def test_fail_open_when_hypervisor_unreachable(db, seeded, px, caplog):
    px.fail = True
    assert capacity.host_totals() is None
    assert capacity.available(db) is None
    assert capacity.fits(db, seeded["big_plan"]) is True
    assert "admitting without a capacity check" in caplog.text
    assert px.calls == 1
    capacity.fits(db, seeded["big_plan"])  # the failure is cached too — no re-probe per create
    assert px.calls == 1
    # a payload without totals is treated the same way
    capacity.reset()
    px.fail, px.status = False, {"cpuinfo": {}, "memory": {}}
    assert capacity.fits(db, seeded["big_plan"]) is True


def test_create_refused_at_capacity(db, seeded, px, monkeypatch):
    # shrink the node so the second 8 GB server doesn't fit: 24 GB total - 16 GB reserve = 8 GB
    px.status = {"cpuinfo": {"cpus": 16}, "memory": {"total": 24 * 1024**3}}
    monkeypatch.setattr(get_settings(), "HOST_RAM_RESERVE_GB", 16)
    user = seeded["user"]
    user.max_vcpus, user.max_disk_gb, user.max_instances = 64, 1000, 10  # user quota isn't the limit here
    db.commit()
    assert service.create_server(db, user, "a", seeded["big_plan"].slug, seeded["image"].slug)["status"]
    with pytest.raises(service.ServiceError) as ei:
        service.create_server(db, user, "b", seeded["big_plan"].slug, seeded["image"].slug)
    assert ei.value.status == 409
    assert (
        ei.value.message
        == f"Warpyard is at capacity right now — try a smaller plan or email {get_settings().CONTACT_EMAIL}."
    )
    assert db.query(Job).filter_by(type="instance.create").count() == 1
    # a smaller plan still fits? no: 8 GB - 8 GB committed = 0 left
    with pytest.raises(service.ServiceError, match="at capacity"):
        service.create_server(db, user, "c", seeded["plan"].slug, seeded["image"].slug)
    # vCPU is checked the same way
    px.status = {"cpuinfo": {"cpus": 2}, "memory": {"total": 1024 * 1024**3}}  # 6 vCPU, plenty of RAM
    capacity.reset()
    with pytest.raises(service.ServiceError, match="at capacity"):  # 4 committed + 4 > 6
        service.create_server(db, user, "d", seeded["big_plan"].slug, seeded["image"].slug)
    assert service.create_server(db, user, "e", seeded["plan"].slug, seeded["image"].slug)  # 4 + 1 <= 6


def test_resize_checks_only_upsizes_and_releases_current_plan(db, seeded, px, monkeypatch):
    # node hands out exactly 8 GB: a big-plan server fills it
    px.status = {"cpuinfo": {"cpus": 16}, "memory": {"total": 24 * 1024**3}}
    monkeypatch.setattr(get_settings(), "HOST_RAM_RESERVE_GB", 16)
    user = seeded["user"]
    user.max_vcpus, user.max_disk_gb = 64, 1000
    db.commit()
    small = _server(db, seeded, seeded["plan"], label="small")
    # 1 GB committed, 7 left: an upsize to 8 GB needs 8 - 1 = 7 more → fits exactly because the
    # current plan is released by the move
    assert service.resize_server(db, user, small.id, seeded["big_plan"].slug)["status"] == "accepted"
    # now another server: the node is full
    _server(db, seeded, seeded["big_plan"], label="big")
    db.delete(db.scalar(select(Job)))  # clear the resize job so `small` is free again
    db.commit()
    with pytest.raises(service.ServiceError, match="at capacity"):
        service.resize_server(db, user, small.id, seeded["big_plan"].slug)  # 8 GB committed by `big` already
    # disk-only growth skips the RAM/vCPU check (only the pool headroom matters; fails open here)
    same = Plan(
        slug="wy-1-1-bigdisk", name="1GB big disk", vcpus=1, memory_mb=1024, disk_gb=80, transfer_gb=1, price_cents=1
    )
    db.add(same)
    db.commit()
    px.fail = True
    capacity.reset()
    px.calls = 0
    assert service.resize_server(db, user, small.id, same.slug)["status"] == "accepted"
    assert px.calls == 1


def test_new_page_shows_capacity_and_greys_plans(client, db, seeded, px, monkeypatch):
    px.status = {"cpuinfo": {"cpus": 16}, "memory": {"total": 20 * 1024**3}}  # 4 GB to hand out
    monkeypatch.setattr(get_settings(), "HOST_RAM_RESERVE_GB", 16)
    user = seeded["user"]
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    client.post("/login", data={"email": user.email, "password": "pw12345678"})
    page = client.get("/new").text
    assert "Capacity available: <b" in page and "48 vCPU · 4 GB RAM" in page
    # the 1 GB plan fits and is the default; the 8 GB plan is greyed + disabled
    assert f'value="{seeded["plan"].slug}" checked' in page
    assert f'value="{seeded["big_plan"].slug}"  disabled' in page and "at capacity" in page
    # unknown capacity: no line, nothing greyed
    px.fail = True
    capacity.reset()
    page = client.get("/new").text
    assert "Capacity available" not in page and "disabled" not in page.split('name="plan"')[1][:80]


def test_disk_headroom(db, seeded, px):
    # 1000 GB pool, 100 used, 85% cap → 750 GB headroom
    assert capacity.available(db)["disk_gb"] == 750
    big = seeded["big_plan"]
    assert capacity.fits(db, big)
    px.storage = [{"storage": "vmpool", "total": 1000 * GB, "used": (850 - big.disk_gb + 1) * GB}]
    capacity.reset()
    assert not capacity.fits(db, big)  # one GB over the cap
    # a resize only needs the disk growth: same-disk upsize still fits a nearly full pool
    mine = _server(db, seeded, big)
    assert capacity.fits(db, big, exclude_instance_id=mine.id)
    # unreadable / missing pool → disk check skipped, RAM/vCPU check still runs
    px.storage = [{"storage": "other", "total": 1, "used": 1}]
    capacity.reset()
    assert capacity.available(db)["disk_gb"] is None and capacity.fits(db, big)


def test_resize_disk_growth_is_checked(db, seeded, px):
    user = seeded["user"]
    user.max_vcpus, user.max_disk_gb = 64, 1000
    db.commit()
    small = _server(db, seeded, seeded["plan"], label="small")
    bigdisk = Plan(
        slug="wy-1-1-hd", name="1GB big disk", vcpus=1, memory_mb=1024, disk_gb=500, transfer_gb=1, price_cents=1
    )
    db.add(bigdisk)
    db.commit()
    px.storage = [{"storage": "vmpool", "total": 1000 * GB, "used": 600 * GB}]  # 250 GB headroom
    capacity.reset()
    with pytest.raises(service.ServiceError, match="at capacity"):
        service.resize_server(db, user, small.id, bigdisk.slug)
