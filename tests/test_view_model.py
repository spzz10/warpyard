"""Read-only view-model additions for the page rebuild (design/AUDIT.md 8.7): `_server()`
gains created_at / ssh_port / type, `_servers_and_stats()` gains the vCPU and disk tallies,
and the console page passes hostname + SSH endpoint. The existing keys are pinned so the
additions cannot drift what the templates already read."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.responses import HTMLResponse

from app import console, security
from app.models import EdgeMapping, Image, Instance
from app.web import _server, _servers_and_stats

CREATED = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)

# the 38 keys _server() produced before the additions — every server template reads from these
EXISTING_KEYS = {
    "id",
    "label",
    "hostname",
    "status",
    "status_label",
    "tone",
    "ipv4",
    "ssh",
    "plan",
    "image",
    "virt",
    "vmid",
    "busy",
    "running",
    "domains",
    "ports",
    "deploy",
    "connect",
    "image_guidance",
    "transfer",
    "backups_enabled",
    "last_backup_at",
    "gated",
    "previews_enabled",
    "user_data",
    "auto_snapshots",
    "restart_enabled",
    "restart_at",
    "autosleep_days",
    "autosleep_choices",
    "slept_at",
    "sleeping",
    "waking",
    "monitor_id",
    "app_install_secs",
    "addons_url",
    "pushdeploy_remote",
    "addon_setup",
}
NEW_KEYS = {"created_at", "ssh_port", "type", "plan_name", "image_name", "error_summary", "error_detail"}
NEW_KEYS |= {"domains_need_update", "tls_passthrough"}  # custom domains on self-terminating servers
NEW_KEYS |= {"guest"}  # stats add-on
NEW_KEYS |= {"protected"}  # delete protection
NEW_KEYS |= {"notes", "tags"}  # the owner's notes and tags


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    r = client.post("/login", data={"email": user.email, "password": "pw12345678"})
    assert r.status_code in (200, 303)


def _image(db, slug, **kw):
    im = Image(slug=slug, name=slug, distro="ubuntu", version="24.04", template_vmid=9100, **kw)
    db.add(im)
    db.flush()
    return im


def _instance(
    db,
    seeded,
    label,
    *,
    image=None,
    plan=None,
    status="running",
    vmid=None,
    virt="qemu",
    ssh_port=None,
    hostname="auto",
):
    """Same shape as the server-page tests: a row plus (optionally) the platform SSH forward."""
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=(plan or seeded["plan"]).id,
        image_id=(image or seeded["image"]).id,
        label=label,
        hostname=f"{label}.warpyard.test" if hostname == "auto" else hostname,
        status=status,
        vmid=vmid,
        virt=virt,
        created_at=CREATED,
    )
    db.add(i)
    db.flush()
    if ssh_port:
        db.add(EdgeMapping(instance_id=i.id, public_port=ssh_port, target_port=22, protocol="tcp"))
    db.commit()
    return i


def test_server_view_model_additions(db, seeded):
    i = _instance(db, seeded, "web1", vmid=91000, ssh_port=2205)
    v = _server(i)
    assert set(v) == EXISTING_KEYS | NEW_KEYS
    assert v["ssh_port"] == 2205
    assert v["ssh"] == "edge.warpyard.test:2205"  # the port is the one the ssh string carries
    assert v["type"] == "server"
    assert v["created_at"] == CREATED
    assert v["created_at"].utcoffset() == timedelta(0)  # aware UTC even though sqlite hands back a naive column
    # existing keys, unchanged
    assert (v["id"], v["label"], v["hostname"]) == (i.id, "web1", "web1.warpyard.test")
    assert (v["status"], v["status_label"], v["tone"]) == ("running", "Running", "go")
    assert (v["ipv4"], v["plan"], v["image"], v["virt"], v["vmid"]) == ("—", "wy-1-1", "ubuntu-24.04", "qemu", 91000)
    assert v["running"] is True and v["busy"] is False and v["sleeping"] is False and v["waking"] is False
    assert v["pushdeploy_remote"] == "ssh://root@edge.warpyard.test:2205/srv/site.git"
    assert v["addon_setup"]["docker"].startswith("ssh -p 2205 root@edge.warpyard.test ")
    assert v["addons_url"] == "https://app.warpyard.test/setup.sh"
    assert v["deploy"] is None and v["connect"] is None and v["domains"] == []
    assert [p["public_port"] for p in v["ports"]] == [2205]


def test_server_before_the_ssh_forward_exists(db, seeded):
    i = _instance(db, seeded, "web2", status="provisioning", hostname=None)
    v = _server(i)
    assert v["ssh_port"] is None and v["ssh"] == "—"
    assert v["hostname"] == "web2.warpyard.test"  # the label under the base domain until provisioning stamps one
    assert v["pushdeploy_remote"] is None and v["addon_setup"] == {"docker": None, "pushdeploy": None, "domains": None}
    assert (v["status_label"], v["tone"], v["busy"], v["running"], v["vmid"]) == ("Creating", "work", True, False, "—")


@pytest.mark.parametrize(
    ("virt", "image_kw", "expected"),
    [
        ("qemu", None, "server"),  # the seeded OS image
        ("qemu", {"category": "custom"}, "server"),  # a member's saved image
        ("qemu", {"category": "app"}, "app"),
        ("qemu", {"category": "game", "lgsm_game": "cs2server"}, "game"),
        ("qemu", {"lgsm_game": "mcserver"}, "game"),  # an lgsm game is a game whatever its category says
        ("lxc", {"virt": "lxc"}, "container"),
        ("lxc", {"virt": "lxc", "category": "app"}, "container"),  # containers group by virt first, like the picker
    ],
)
def test_server_type(db, seeded, virt, image_kw, expected):
    im = _image(db, "img", **image_kw) if image_kw is not None else None
    i = _instance(db, seeded, "srv", image=im, virt=virt, vmid=91000)
    assert _server(i)["type"] == expected


def test_stats_tally_plan_sizes_against_the_quotas(db, seeded):
    _instance(db, seeded, "a", vmid=91001)  # wy-1-1: 1 vCPU, 20 GB
    _instance(db, seeded, "b", plan=seeded["big_plan"], status="stopped", vmid=91002)  # wy-4-8: 4 vCPU, 80 GB
    _instance(db, seeded, "gone", plan=seeded["big_plan"], status="destroyed")  # destroyed: counted nowhere
    servers, stats = _servers_and_stats(seeded["user"], db)
    assert [s["label"] for s in servers] == ["a", "b"]
    assert stats == {
        "total": 2,
        "running": 1,
        "limit": 2,
        "vcpus_used": 5,
        "vcpus_limit": 4,
        "disk_used_gb": 100,
        "disk_limit_gb": 80,
        "sleeping": 0,
        "attention": 0,
        "sparks": {},  # no usage samples yet: no CPU traces
    }


def test_stats_with_no_servers(db, seeded):
    servers, stats = _servers_and_stats(seeded["user"], db)
    assert servers == []
    assert stats == {
        "total": 0,
        "running": 0,
        "limit": 2,
        "vcpus_used": 0,
        "vcpus_limit": 4,
        "disk_used_gb": 0,
        "disk_limit_gb": 80,
        "sleeping": 0,
        "attention": 0,
        "sparks": {},
    }


def test_console_context_carries_hostname_and_ssh(client, db, seeded, monkeypatch):
    """The console header needs the public name and the SSH endpoint — the very strings the
    server page shows, so they come from the same helpers `_server()` uses."""
    i = _instance(db, seeded, "web1", vmid=91000, ssh_port=2205)

    class _Pve:
        def __init__(self, role="power"):
            pass

        def vncproxy(self, vmid, vt="qemu"):
            return {"ticket": "PVEVNC:stub", "port": 5900}

    monkeypatch.setattr("app.proxmox.ProxmoxClient", _Pve)
    seen = {}

    def capture(request, name, context, **kw):  # the template itself is the page rebuild's concern
        seen.update(context, _template=name)
        return HTMLResponse("ok")

    monkeypatch.setattr(console.templates, "TemplateResponse", capture)
    _login(client, db, seeded["user"])
    assert client.get(f"/servers/{i.id}/console").status_code == 200
    assert seen["_template"] == "console.html"
    assert (seen["hostname"], seen["ssh"]) == ("web1.warpyard.test", "edge.warpyard.test:2205")
    v = _server(i)
    assert (seen["hostname"], seen["ssh"]) == (v["hostname"], v["ssh"])
    assert (seen["label"], seen["instance_id"], seen["vnc_password"]) == ("web1", i.id, "PVEVNC:stub")
    assert seen["token"]


def test_cpu_traces_are_built_per_running_server_from_its_own_samples(db, seeded):
    from app.models import UsageSample
    from app.web import _cpu_sparks

    a = _instance(db, seeded, "a", vmid=91003)
    b = _instance(db, seeded, "b", vmid=91004)
    for v in (0.1, 0.5, 2.0):  # 2.0 is clamped to 100%
        db.add(UsageSample(instance_id=a.id, netin_bytes=0, netout_bytes=0, cpu=v))
    db.add(UsageSample(instance_id=b.id, netin_bytes=0, netout_bytes=0, cpu=0.3))  # one sample: no trace
    db.commit()
    sparks = _cpu_sparks(db, [a.id, b.id])
    assert set(sparks) == {a.id} and sparks[a.id]["last"] == 100
    assert sparks[a.id]["points"] == "0.0,20.0 50.0,12.0 100.0,2.0"  # scaled to its own peak (100%)
    assert _cpu_sparks(db, []) == {}
    _, stats = _servers_and_stats(seeded["user"], db)
    assert set(stats["sparks"]) == {a.id}
