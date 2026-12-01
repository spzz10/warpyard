"""LXC container support: virt stamping, capability gating, and the lxc job paths."""

import pytest
from sqlalchemy import select

from app import ipam, service
from app.models import Image, Instance, IpAddress, Job
from app.proxmox import ProxmoxClient


@pytest.fixture()
def ct_image(db):
    im = Image(
        slug="ubuntu-24.04-ct",
        name="Ubuntu 24.04 (Container)",
        distro="ubuntu",
        version="24.04",
        template_vmid=0,
        virt="lxc",
        ostemplate="local:vztmpl/wy-ubuntu-24.04-ct.tar.zst",
        min_disk_gb=8,
    )
    db.add(im)
    db.commit()
    return im


def _ip_pool(db):
    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    db.commit()


# ── service layer ────────────────────────────────────────────────────────────


def test_create_stamps_virt_and_defaults_tls_off(db, seeded, ct_image):
    out = service.create_server(db, seeded["user"], "ct1", seeded["plan"].slug, ct_image.slug)
    assert out["virt"] == "lxc"
    i = db.scalar(select(Instance).where(Instance.label == "ct1"))
    assert i.virt == "lxc"
    assert i.tls_passthrough is False  # containers are always edge-terminated


def test_create_rejects_explicit_tls_for_containers(db, seeded, ct_image):
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, seeded["user"], "ct2", seeded["plan"].slug, ct_image.slug, tls_passthrough=True)
    assert e.value.status == 422
    assert "TLS" in e.value.message


def test_create_rejects_ct_image_without_ostemplate(db, seeded):
    broken = Image(slug="broken-ct", name="Broken", distro="x", version="1", template_vmid=0, virt="lxc", ostemplate="")
    db.add(broken)
    db.commit()
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, seeded["user"], "ct3", seeded["plan"].slug, "broken-ct")
    assert e.value.status == 422


def test_qemu_create_unaffected(db, seeded):
    out = service.create_server(db, seeded["user"], "vm1", seeded["plan"].slug, seeded["image"].slug)
    assert out["virt"] == "qemu"
    i = db.scalar(select(Instance).where(Instance.label == "vm1"))
    assert i.tls_passthrough is True  # os default stays on for VMs


def test_list_images_reports_virt(db, seeded, ct_image):
    by_slug = {im["slug"]: im for im in service.list_images(db)}
    assert by_slug["ubuntu-24.04-ct"]["virt"] == "lxc"
    assert by_slug[seeded["image"].slug]["virt"] == "qemu"


def test_virt_caps_lookup():
    assert service.virt_supports("qemu", "tls_passthrough")
    assert not service.virt_supports("lxc", "tls_passthrough")
    assert service.virt_supports("lxc", "anything-unlisted")  # unlisted features default to both


# ── proxmox client ───────────────────────────────────────────────────────────


def test_seg_rejects_unknown_virt():
    with pytest.raises(ValueError):
        ProxmoxClient._seg("vmware")
    assert ProxmoxClient._seg("lxc") == "lxc"
    assert ProxmoxClient._seg("qemu") == "qemu"


# ── job handlers ─────────────────────────────────────────────────────────────


class RecordingPx:
    """Stand-in ProxmoxClient shared by all roles; records every call."""

    calls: list = []
    existing: set = set()

    def __init__(self, role="config"):
        self.role = role

    def _rec(self, _call, **kw):
        RecordingPx.calls.append((_call, kw))
        return "UPID:fake"

    def vm_status(self, vmid, vt="qemu"):
        self._rec("vm_status", vmid=vmid, vt=vt)
        if vmid not in RecordingPx.existing:
            from app.proxmox import ProxmoxError

            raise ProxmoxError("does not exist")
        return {"status": "stopped"}

    def task_status(self, upid):
        return {"status": "stopped", "exitstatus": "OK"}

    def pool_vmids(self):
        return set(RecordingPx.existing)

    def ct_net0(self, mac, ip_cidr, gateway, rate_mbps):
        return ProxmoxClient.ct_net0(self, mac, ip_cidr, gateway, rate_mbps)

    def create_ct(self, vmid, **kw):
        RecordingPx.existing.add(vmid)
        return self._rec("create_ct", vmid=vmid, **kw)

    def clone(self, template_vmid, new_vmid, **kw):
        RecordingPx.existing.add(new_vmid)
        return self._rec("clone", template_vmid=template_vmid, new_vmid=new_vmid, **kw)

    def set_cloudinit(self, *a, **kw):
        return self._rec("set_cloudinit", **kw)

    def set_nic(self, *a, **kw):
        return self._rec("set_nic", **kw)

    def set_config(self, vmid, vt="qemu", **kw):
        return self._rec("set_config", vmid=vmid, vt=vt, **kw)

    def set_resources(self, vmid, vcpus, memory_mb, vt="qemu"):
        return self._rec("set_resources", vmid=vmid, vt=vt)

    def resize_disk(self, vmid, disk, size_gb, vt="qemu"):
        return self._rec("resize_disk", vmid=vmid, disk=disk, size_gb=size_gb, vt=vt)

    def apply_ipfilter(self, vmid, ip, mac, peer_ips=None, vt="qemu"):
        return self._rec("apply_ipfilter", vmid=vmid, vt=vt)

    def start(self, vmid, vt="qemu"):
        return self._rec("start", vmid=vmid, vt=vt)

    def stop(self, vmid, vt="qemu"):
        return self._rec("stop", vmid=vmid, vt=vt)

    def delete(self, vmid, vt="qemu"):
        RecordingPx.existing.discard(vmid)
        return self._rec("delete", vmid=vmid, vt=vt)

    def set_peers(self, vmid, peer_ips, vt="qemu"):
        return self._rec("set_peers", vmid=vmid, vt=vt)

    def list_snapshots(self, vmid, vt="qemu"):
        return []

    def snapshot(self, vmid, name, description="", vt="qemu"):
        return self._rec("snapshot", vmid=vmid, name=name, vt=vt)


@pytest.fixture()
def px(monkeypatch):
    import app.jobs.handlers as handlers

    RecordingPx.calls = []
    RecordingPx.existing = set()
    monkeypatch.setattr(handlers, "ProxmoxClient", RecordingPx)
    return RecordingPx


def _called(px, name):
    return [kw for n, kw in px.calls if n == name]


def test_lxc_create_uses_pct_create_not_clone(db, seeded, ct_image, px):
    _ip_pool(db)
    service.create_server(db, seeded["user"], "ctjob", seeded["plan"].slug, ct_image.slug)
    import app.jobs.handlers as handlers

    job = db.scalar(select(Job).where(Job.type == "instance.create"))
    handlers.instance_create(db, job)

    assert not _called(px, "clone") and not _called(px, "set_cloudinit") and not _called(px, "set_nic")
    (created,) = _called(px, "create_ct")
    assert created["ostemplate"] == ct_image.ostemplate
    assert created["disk_gb"] == seeded["plan"].disk_gb
    assert "name=eth0" in created["net0"] and "firewall=1" in created["net0"] and "tag=" in created["net0"]
    assert _called(px, "apply_ipfilter")[0]["vt"] == "lxc"
    assert _called(px, "start")[0]["vt"] == "lxc"
    i = db.scalar(select(Instance).where(Instance.label == "ctjob"))
    assert i.status == "booting" and i.vmid is not None


def test_qemu_create_still_clones(db, seeded, px):
    _ip_pool(db)
    service.create_server(db, seeded["user"], "vmjob", seeded["plan"].slug, seeded["image"].slug)
    import app.jobs.handlers as handlers

    job = db.scalar(select(Job).where(Job.type == "instance.create"))
    handlers.instance_create(db, job)
    assert _called(px, "clone") and _called(px, "set_cloudinit")
    assert not _called(px, "create_ct")
    assert _called(px, "apply_ipfilter")[0]["vt"] == "qemu"


def test_lxc_resize_targets_rootfs_and_rewrites_net0(db, seeded, ct_image, px):
    _ip_pool(db)
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=ct_image.id, label="ctr", virt="lxc", vmid=90100
    )
    i.status = "running"
    db.add(i)
    db.flush()
    ip = db.scalar(select(IpAddress).where(IpAddress.instance_id.is_(None)))
    ip.instance_id = i.id
    ip.mac = "BC:24:11:00:00:01"
    db.commit()
    px.existing.add(90100)

    import app.jobs.handlers as handlers

    job = Job(type="instance.resize", instance_id=i.id, payload={"plan_id": seeded["big_plan"].id})
    db.add(job)
    db.commit()
    handlers.instance_resize(db, job)

    (rz,) = _called(px, "resize_disk")
    assert rz["disk"] == "rootfs" and rz["vt"] == "lxc"
    assert _called(px, "set_resources")[0]["vt"] == "lxc"
    net0_writes = [kw for kw in _called(px, "set_config") if "net0" in kw]
    assert net0_writes and "hwaddr=BC:24:11:00:00:01" in net0_writes[0]["net0"]
    assert not _called(px, "set_nic")  # the qemu path must not run


def test_lxc_destroy_uses_lxc_endpoint(db, seeded, ct_image, px, monkeypatch):
    from app import pbs

    forgot = []
    monkeypatch.setattr(pbs, "forget_group", lambda vmid, backup_type="vm": forgot.append((vmid, backup_type)))
    _ip_pool(db)
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=ct_image.id, label="ctd", virt="lxc", vmid=90101
    )
    i.status = "running"
    db.add(i)
    db.commit()
    px.existing.add(90101)

    import app.jobs.handlers as handlers

    job = Job(type="instance.destroy", instance_id=i.id)
    db.add(job)
    db.commit()
    handlers.instance_destroy(db, job)
    assert _called(px, "delete")[0]["vt"] == "lxc"
    assert i.status == "destroyed"
    assert forgot == [(90101, "ct")]  # forgotten even though the backups add-on is off


def test_restore_volid_check_uses_ct_prefix(db, seeded, ct_image, px):
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=ct_image.id, label="ctb", virt="lxc", vmid=90102
    )
    i.status = "running"
    db.add(i)
    db.commit()

    import app.jobs.handlers as handlers

    bad = Job(type="instance.restore_backup", instance_id=i.id, payload={"volid": "pbs:backup/vm/90102/2026-01-01"})
    db.add(bad)
    db.commit()
    with pytest.raises(RuntimeError):
        handlers.instance_restore_backup(db, bad)


def test_ct_net0_shape():
    s = ProxmoxClient.ct_net0(
        None, mac="BC:24:11:AA:BB:CC", ip_cidr="10.66.0.100/24", gateway="10.66.0.1", rate_mbps=100
    )
    assert s.startswith("name=eth0,")
    for part in (
        "bridge=",
        "hwaddr=BC:24:11:AA:BB:CC",
        "ip=10.66.0.100/24",
        "gw=10.66.0.1",
        "tag=",
        "rate=12",
        "firewall=1",
    ):
        assert part in s


def test_guest_gone_matches_both_error_shapes():
    from app.jobs.handlers import _guest_gone
    from app.proxmox import ProxmoxError

    assert _guest_gone(ProxmoxError("Configuration file 'nodes/x/qemu-server/90001.conf' does not exist"))
    assert _guest_gone(ProxmoxError('403: {"message":"Permission check failed (/vms/90020, VM.Audit)"}'))
    assert not _guest_gone(ProxmoxError("500: internal error"))
