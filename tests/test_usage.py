"""Usage accounting (app/usage.py): counter delta math incl. resets and month rollover, the
reconciler usage pass (one cluster_vms call, samples, pruning, guarded failure), transfer
threshold emails firing once per month (owner + admin copy), the throttle/restore job path with
a stubbed Proxmox, sustained-CPU detection from synthetic samples, and the UI/API surfaces."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app import mailer, reconciler, security, service, usage
from app.api_auth import generate_key
from app.config import get_settings
from app.jobs import handlers, queue
from app.models import ApiKey, Event, Instance, InstanceUsage, IpAddress, Job, UsageSample, User
from app.proxmox import ProxmoxError

GB = usage.GB
T0 = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)


class FakePx:
    """cluster_vms-only stub: {vmid: {netin, netout, cpu, status}}; counts calls."""

    def __init__(self, rows: dict[int, dict] | None = None, fail: bool = False):
        self.rows = rows or {}
        self.fail = fail
        self.calls = 0

    def cluster_vms(self):
        self.calls += 1
        if self.fail:
            raise ProxmoxError("stubbed: hypervisor unreachable")
        return [
            {"vmid": v, "type": "qemu", "status": "running", "cpu": 0.1, "netin": 0, "netout": 0} | r
            for v, r in self.rows.items()
        ]

    # the drift-repair part of the reconciler
    def pool_vmids(self):
        return set(self.rows)

    def vm_status(self, vmid, vt="qemu"):
        return {"status": self.rows[vmid].get("status", "running")}


@pytest.fixture()
def sent(monkeypatch):
    calls = []

    def fake(to, label, hostname, kind, **kw):
        calls.append({"to": to, "label": label, "kind": kind, **kw})
        return True

    monkeypatch.setattr(mailer, "send_usage_alert", fake)
    return calls


@pytest.fixture()
def admin(db):
    u = User(email="ops@example.org", password_hash=security.hash_password("pw12345678"), is_admin=True)
    db.add(u)
    db.commit()
    return u


_vmid = iter(range(95000, 95999))


def _instance(db, seeded, status="running", label="web1", plan_key="plan", with_ip=True):
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded[plan_key].id,
        image_id=seeded["image"].id,
        label=label,
        hostname=f"{label}.warpyard.test",
        status=status,
        vmid=next(_vmid),
    )
    db.add(i)
    db.commit()
    if with_ip:
        db.add(
            IpAddress(address=f"10.66.0.{i.id + 10}", gateway="10.66.0.1", instance_id=i.id, mac="BC:24:11:00:00:01")
        )
        db.commit()
    return i


def _usage(db, i):
    return db.get(InstanceUsage, i.id)


# ── delta math ─────────────────────────────────────────────────────────────────
def test_first_sample_counts_nothing_then_deltas():
    u = InstanceUsage(instance_id=1, month="2026-09", month_in_bytes=0.0, month_out_bytes=0.0)
    assert usage.apply_counters(u, 1000, 500, T0) == (0, 0)
    assert usage.apply_counters(u, 1600, 900, T0 + timedelta(minutes=2)) == (600, 400)
    assert (u.month_in_bytes, u.month_out_bytes) == (600, 400)
    assert (u.last_netin, u.last_netout) == (1600, 900)


def test_counter_reset_counts_the_new_value():
    u = InstanceUsage(instance_id=1, month="2026-09", month_in_bytes=0.0, month_out_bytes=0.0)
    usage.apply_counters(u, 5000, 5000, T0)
    # reboot: counters restart from 0 and have already moved 120/80 bytes
    assert usage.apply_counters(u, 120, 80, T0 + timedelta(minutes=2)) == (120, 80)
    assert (u.month_in_bytes, u.month_out_bytes) == (120, 80)


def test_month_rollover_zeroes_totals():
    u = InstanceUsage(instance_id=1, month="2026-09", month_in_bytes=0.0, month_out_bytes=0.0)
    usage.apply_counters(u, 0, 0, datetime(2026, 9, 30, 23, 58, tzinfo=UTC))
    usage.apply_counters(u, 3 * GB, GB, datetime(2026, 9, 30, 23, 59, tzinfo=UTC))
    assert u.month_in_bytes == 3 * GB
    usage.apply_counters(u, 3 * GB + 10, GB + 5, datetime(2026, 10, 1, 0, 1, tzinfo=UTC))
    assert u.month == "2026-10"
    assert (u.month_in_bytes, u.month_out_bytes) == (10, 5)


# ── the pass ───────────────────────────────────────────────────────────────────
def test_pass_samples_fleet_with_one_call_and_exposes_transfer(db, seeded, sent, monkeypatch):
    a = _instance(db, seeded, label="a")
    b = _instance(db, seeded, label="b", status="stopped")
    px = FakePx({a.vmid: {"netin": 10 * GB, "netout": 2 * GB}, b.vmid: {"status": "stopped", "cpu": 0}})
    usage.sample_fleet(db, px, now=T0)
    usage.sample_fleet(
        db,
        FakePx({a.vmid: {"netin": 12 * GB, "netout": 2.5 * GB}, b.vmid: {"status": "stopped"}}),
        now=T0 + timedelta(minutes=2),
    )
    assert px.calls == 1
    assert (
        db.scalar(
            select(UsageSample).where(UsageSample.instance_id == a.id).order_by(UsageSample.id.desc())
        ).netin_bytes
        == 2 * GB
    )
    # a stopped guest records no cpu, a running one does
    assert db.scalar(select(UsageSample).where(UsageSample.instance_id == b.id)).cpu is None
    assert db.scalar(select(UsageSample).where(UsageSample.instance_id == a.id)).cpu == 0.1
    db.expire_all()
    t = usage.transfer_json(a, now=T0)
    assert t == {
        "month": "2026-09",
        "used_gb": 2.5,
        "in_gb": 2.0,
        "out_gb": 0.5,
        "allowance_gb": 500,
        "pct": 0,
        "throttled": False,
    }
    monkeypatch.setattr(usage, "utcnow", lambda: T0)  # server_json reads "this month"
    assert service.server_json(a)["transfer"]["used_gb"] == 2.5
    assert sent == []


def test_transfer_json_ignores_totals_from_an_old_month(db, seeded):
    a = _instance(db, seeded)
    db.add(InstanceUsage(instance_id=a.id, month="2026-08", month_in_bytes=100 * GB, month_out_bytes=0.0))
    db.commit()
    db.expire_all()
    assert usage.transfer_json(a, now=T0)["used_gb"] == 0.0


def test_proxmox_failure_skips_the_pass_without_crashing(db, seeded, sent, caplog):
    a = _instance(db, seeded)
    assert reconciler.usage_pass(db, FakePx(fail=True)) is None
    assert db.scalar(select(UsageSample)) is None
    assert "usage pass skipped" in caplog.text
    # the full reconciler still runs its drift repair and returns cleanly
    assert reconciler.reconcile(db, px=FakePx({a.vmid: {}})) == []
    assert db.scalar(select(UsageSample).where(UsageSample.instance_id == a.id)) is not None


def test_pass_prunes_old_samples(db, seeded):
    a = _instance(db, seeded)
    db.add(UsageSample(instance_id=a.id, netin_bytes=1, netout_bytes=1, sampled_at=T0 - timedelta(days=70)))
    db.add(UsageSample(instance_id=a.id, netin_bytes=1, netout_bytes=1, sampled_at=T0 - timedelta(days=10)))
    db.commit()
    usage.sample_fleet(db, FakePx({a.vmid: {}}), now=T0)
    ages = sorted((T0 - s.sampled_at.replace(tzinfo=UTC)).days for s in db.scalars(select(UsageSample)))
    assert ages == [0, 10]


# ── threshold emails ───────────────────────────────────────────────────────────
def test_threshold_emails_fire_once_per_month_to_owner_and_admins(db, seeded, admin, sent):
    a = _instance(db, seeded)  # plan: 500 GB
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 0, "netout": 0}}), now=T0)
    # 79%: nothing
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 395 * GB, "netout": 0}}), now=T0 + timedelta(minutes=2))
    assert sent == []
    # 81%: one owner mail + one admin copy
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 405 * GB, "netout": 0}}), now=T0 + timedelta(minutes=4))
    assert [(m["to"], m["kind"], m.get("admin_copy", False)) for m in sent] == [
        (seeded["user"].email, "transfer-80", False),
        (admin.email, "transfer-80", True),
    ]
    assert sent[0]["used_gb"] == 405.0 and sent[0]["allowance_gb"] == 500 and sent[0]["month"] == "2026-09"
    assert sent[1]["owner"] == seeded["user"].email
    # still over 80%: no repeat
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 420 * GB, "netout": 0}}), now=T0 + timedelta(minutes=6))
    assert len(sent) == 2
    # 100% (in + out): one more per recipient
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 420 * GB, "netout": 80 * GB}}), now=T0 + timedelta(minutes=8))
    assert [m["kind"] for m in sent] == ["transfer-80", "transfer-80", "transfer-100", "transfer-100"]
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 500 * GB, "netout": 80 * GB}}), now=T0 + timedelta(minutes=10))
    assert len(sent) == 4
    db.expire_all()
    u = _usage(db, a)
    assert (u.alerted_80_month, u.alerted_100_month, u.throttled_month) == ("2026-09", "2026-09", None)
    assert {e.action for e in db.scalars(select(Event).where(Event.instance_id == a.id))} >= {
        "usage.transfer-80",
        "usage.transfer-100",
    }
    # default action is alert-only: no NIC job was queued
    assert db.scalar(select(Job).where(Job.type == usage.JOB_NIC_RATE)) is None
    # new month: totals reset, markers re-arm — crossing both thresholds at once sends only the 100% notice
    usage.sample_fleet(
        db, FakePx({a.vmid: {"netin": 500 * GB, "netout": 80 * GB}}), now=datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    )
    assert len(sent) == 4
    usage.sample_fleet(
        db, FakePx({a.vmid: {"netin": 1100 * GB, "netout": 80 * GB}}), now=datetime(2026, 10, 1, 0, 2, tzinfo=UTC)
    )
    assert [m["kind"] for m in sent[4:]] == ["transfer-100", "transfer-100"]
    assert sent[4]["month"] == "2026-10"


def test_unmetered_plan_never_alerts(db, seeded, sent):
    seeded["plan"].transfer_gb = 0
    db.commit()
    a = _instance(db, seeded)
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 0, "netout": 0}}), now=T0)
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 9000 * GB, "netout": 0}}), now=T0 + timedelta(minutes=2))
    assert sent == []
    db.expire_all()
    assert service.server_json(a)["transfer"]["pct"] is None


def test_usage_alert_subjects_and_platform_domain_skip(monkeypatch):
    mails = []
    monkeypatch.setattr(
        mailer, "send_email", lambda to, subject, html, text=None: mails.append((to, subject, text)) or True
    )
    facts = {
        "server_id": 7,
        "month": "2026-09",
        "used_gb": 405.0,
        "allowance_gb": 500,
        "action": "alert",
        "throttle_mbps": 5,
    }
    assert mailer.send_usage_alert("friend@example.com", "web1", "web1.warpyard.test", "transfer-80", **facts)
    assert mailer.send_usage_alert("friend@example.com", "web1", "web1.warpyard.test", "transfer-100", **facts)
    assert mailer.send_usage_alert(
        "friend@example.com", "web1", "web1.warpyard.test", "cpu", server_id=7, hours=6, avg_pct=97
    )
    assert mailer.send_usage_alert(
        "ops@example.org",
        "web1",
        "web1.warpyard.test",
        "cpu",
        server_id=7,
        hours=6,
        avg_pct=97,
        admin_copy=True,
        owner="friend@example.com",
    )
    assert [m[1] for m in mails] == [
        "Your server 'web1' has used 80% of its monthly transfer",
        "Your server 'web1' has reached its monthly transfer allowance",
        "Sustained high CPU on 'web1'",
        "[Warpyard] Sustained high CPU on 'web1'",
    ]
    assert "405.0 GB of its 500 GB" in mails[0][2] and "one more notice" in mails[0][2]
    assert "normal network rate" in mails[1][2]
    assert "last 6 hours" in mails[2][2] and "/docs/platform#expectations" in mails[2][2] and "<b>" not in mails[2][2]
    assert "copy of the notice sent to friend@example.com" in mails[3][2]
    # throttle wording when the cap action is throttle
    assert mailer.send_usage_alert(
        "friend@example.com", "web1", "h", "transfer-100", **(facts | {"action": "throttle"})
    )
    assert "reduced to 5 Mbps" in mails[-1][2]
    # platform-domain inboxes are skipped, unknown kinds refused
    assert mailer.send_usage_alert("dev@warpyard.test", "web1", "h", "cpu", server_id=7) is False
    assert mailer.send_usage_alert("friend@example.com", "web1", "h", "nope", server_id=7) is False
    assert len(mails) == 5


# ── throttle path ──────────────────────────────────────────────────────────────
class FakeCfgPx:
    calls: list = []

    def __init__(self, role="config"):
        self.role = role

    def set_nic(self, vmid, mac, rate_mbps):
        FakeCfgPx.calls.append(("set_nic", vmid, rate_mbps))

    def set_config(self, vmid, vt="qemu", **cfg):
        FakeCfgPx.calls.append(("set_config", vmid, vt, cfg))

    def ct_net0(self, mac, ip_cidr, gateway, rate_mbps):
        return f"name=eth0,hwaddr={mac},ip={ip_cidr},gw={gateway},rate={max(1, rate_mbps // 8)}"


@pytest.fixture()
def cfg_px(monkeypatch):
    FakeCfgPx.calls = []
    monkeypatch.setattr(handlers, "ProxmoxClient", FakeCfgPx)
    return FakeCfgPx


def _run_job(db, job):
    handlers.HANDLERS[job.type](db, job)
    queue.succeed(db, job)


def test_throttle_at_100_and_restore_next_month(db, seeded, sent, cfg_px, monkeypatch):
    monkeypatch.setattr(get_settings(), "TRANSFER_CAP_ACTION", "throttle")
    a = _instance(db, seeded)
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 0, "netout": 0}}), now=T0)
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 300 * GB, "netout": 250 * GB}}), now=T0 + timedelta(minutes=2))
    job = db.scalar(select(Job).where(Job.type == usage.JOB_NIC_RATE))
    assert job is not None and job.payload == {"rate_mbps": 5, "reason": "throttle"}
    assert sent[0]["kind"] == "transfer-100" and sent[0]["action"] == "throttle" and sent[0]["throttle_mbps"] == 5
    db.expire_all()
    assert _usage(db, a).throttled_month == "2026-09"
    with monkeypatch.context() as m:
        m.setattr(usage, "utcnow", lambda: T0)  # server_json reads "this month"
        assert service.server_json(a)["transfer"]["throttled"] is True
    # the job applies the rate through the plan-rate helper
    _run_job(db, queue.claim(db, "w1"))
    assert cfg_px.calls == [("set_nic", a.vmid, 5)]
    # more traffic in the same month: no second job, no second mail
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 400 * GB, "netout": 250 * GB}}), now=T0 + timedelta(minutes=4))
    assert db.scalar(select(Job).where(Job.type == usage.JOB_NIC_RATE, Job.status == "queued")) is None
    assert len(sent) == 1
    # month rollover: the plan rate comes back
    usage.sample_fleet(
        db, FakePx({a.vmid: {"netin": 400 * GB, "netout": 250 * GB}}), now=datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    )
    restore = db.scalar(select(Job).where(Job.type == usage.JOB_NIC_RATE, Job.status == "queued"))
    assert restore.payload == {"rate_mbps": seeded["plan"].net_mbps, "reason": "restore-rate"}
    db.expire_all()
    assert _usage(db, a).throttled_month is None
    _run_job(db, queue.claim(db, "w1"))
    assert cfg_px.calls[-1] == ("set_nic", a.vmid, seeded["plan"].net_mbps)
    assert len(sent) == 1


def test_throttle_retries_when_another_job_holds_the_instance(db, seeded, sent, monkeypatch):
    monkeypatch.setattr(get_settings(), "TRANSFER_CAP_ACTION", "throttle")
    a = _instance(db, seeded)
    queue.enqueue(db, "instance.backup", instance_id=a.id)
    db.commit()
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 0, "netout": 0}}), now=T0)
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 600 * GB, "netout": 0}}), now=T0 + timedelta(minutes=2))
    assert db.scalar(select(Job).where(Job.type == usage.JOB_NIC_RATE)) is None
    db.expire_all()
    assert _usage(db, a).throttled_month is None  # not marked: nothing was applied
    assert len(sent) == 1  # the notice still went out once
    queue.succeed(db, queue.claim(db, "w1"))
    usage.sample_fleet(db, FakePx({a.vmid: {"netin": 600 * GB, "netout": 0}}), now=T0 + timedelta(minutes=4))
    assert db.scalar(select(Job).where(Job.type == usage.JOB_NIC_RATE)) is not None
    assert len(sent) == 1


def test_nic_rate_job_handles_containers_and_missing_ip(db, seeded, cfg_px):
    ct = _instance(db, seeded, label="ct")
    ct.virt = "lxc"
    noip = _instance(db, seeded, label="noip", with_ip=False)
    db.commit()
    for i in (ct, noip):
        queue.enqueue(db, usage.JOB_NIC_RATE, instance_id=i.id, payload={"rate_mbps": 5, "reason": "throttle"})
    db.commit()
    _run_job(db, queue.claim(db, "w1"))
    _run_job(db, queue.claim(db, "w1"))
    assert len(cfg_px.calls) == 1
    kind, vmid, vt, cfg = cfg_px.calls[0]
    assert (kind, vmid, vt) == ("set_config", ct.vmid, "lxc") and "rate=1" in cfg["net0"]
    assert db.scalar(select(Event).where(Event.instance_id == noip.id, Event.action == "instance.nic_rate")) is None


# ── sustained CPU ──────────────────────────────────────────────────────────────
def _cpu_samples(db, i, hours=6, cpu=0.95, every_min=2, coverage=1.0, end=T0):
    n = int(hours * 60 / every_min * coverage)
    for k in range(n):
        db.add(
            UsageSample(
                instance_id=i.id,
                netin_bytes=0,
                netout_bytes=0,
                cpu=cpu,
                sampled_at=end - timedelta(minutes=every_min * k),
            )
        )
    db.commit()


def test_sustained_cpu_alerts_once_then_cooldown(db, seeded, admin, sent):
    a = _instance(db, seeded)
    _cpu_samples(db, a, cpu=0.95)
    usage.sample_fleet(db, FakePx({a.vmid: {"cpu": 0.97}}), now=T0)
    assert [(m["to"], m["kind"]) for m in sent] == [(seeded["user"].email, "cpu"), (admin.email, "cpu")]
    assert sent[0]["hours"] == 6 and sent[0]["avg_pct"] == 95
    db.expire_all()
    assert a.cpu_alerted_at.replace(tzinfo=UTC) == T0
    assert db.scalar(select(Event).where(Event.instance_id == a.id, Event.action == "usage.cpu")) is not None
    # still pegged 10 hours later: inside the 24h cooldown -> silent
    _cpu_samples(db, a, cpu=0.95, end=T0 + timedelta(hours=10))
    usage.sample_fleet(db, FakePx({a.vmid: {"cpu": 0.97}}), now=T0 + timedelta(hours=10))
    assert len(sent) == 2
    # 25 hours later, still pegged: one more notice
    _cpu_samples(db, a, cpu=0.95, end=T0 + timedelta(hours=25))
    usage.sample_fleet(db, FakePx({a.vmid: {"cpu": 0.97}}), now=T0 + timedelta(hours=25))
    assert len(sent) == 4


def test_cpu_needs_full_window_and_high_average(db, seeded, sent):
    sparse = _instance(db, seeded, label="sparse")
    _cpu_samples(db, sparse, cpu=0.99, coverage=0.5)  # half the expected samples: too little history
    warm = _instance(db, seeded, label="warm")
    _cpu_samples(db, warm, cpu=0.85)  # full window, under 90%
    bursty = _instance(db, seeded, label="bursty")
    for k in range(180):  # alternating 100% / 60% -> average 80%
        db.add(
            UsageSample(
                instance_id=bursty.id,
                netin_bytes=0,
                netout_bytes=0,
                cpu=1.0 if k % 2 else 0.6,
                sampled_at=T0 - timedelta(minutes=2 * k),
            )
        )
    stopped = _instance(db, seeded, label="off", status="stopped")
    _cpu_samples(db, stopped, cpu=0.99)  # history, but not running now
    db.commit()
    usage.sample_fleet(
        db, FakePx({i.vmid: {} for i in (sparse, warm, bursty)} | {stopped.vmid: {"status": "stopped"}}), now=T0
    )
    assert sent == []


def test_cpu_rule_is_a_fraction_of_allocation_on_every_plan(db, seeded, sent):
    big = _instance(db, seeded, label="big", plan_key="big_plan")  # 4 vCPU
    _cpu_samples(db, big, cpu=0.92)  # 92% of 4 cores
    usage.sample_fleet(db, FakePx({big.vmid: {}}), now=T0)
    assert [m["label"] for m in sent] == ["big"]


# ── surfaces ───────────────────────────────────────────────────────────────────
def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    client.post("/login", data={"email": user.email, "password": "pw12345678"})


def test_server_page_and_admin_pages_show_transfer(client, db, seeded, admin):
    a = _instance(db, seeded)
    db.add(
        InstanceUsage(
            instance_id=a.id, month=usage.month_key(datetime.now(UTC)), month_in_bytes=12 * GB, month_out_bytes=0.4 * GB
        )
    )
    db.commit()
    _login(client, db, seeded["user"])
    html = client.get(f"/servers/{a.id}").text
    assert "Transfer this month: 12.4 of 500 GB (in + out)" in html
    assert "12.0 GB in + 0.4 GB out = 12.4 GB" in html
    # REST carries it via server_json
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="k", prefix=prefix, key_hash=key_hash))
    db.commit()
    r = client.get(f"/api/v1/servers/{a.id}", headers={"Authorization": f"Bearer {full}"})
    assert r.status_code == 200
    assert r.json()["transfer"] == {
        "month": usage.month_key(datetime.now(UTC)),
        "used_gb": 12.4,
        "in_gb": 12.0,
        "out_gb": 0.4,
        "allowance_gb": 500,
        "pct": 2,
        "throttled": False,
    }
    client.cookies.clear()
    _login(client, db, admin)
    assert "12.4/500 GB this month" in client.get(f"/people/{seeded['user'].id}").text
    people = client.get("/people").text
    assert '<th title="In + out across live servers, this calendar month (UTC)">Transfer</th>' in people
    assert "12.4 GB" in people
    assert "counted per calendar month" in client.get("/docs/platform").text


def test_admin_user_json_carries_transfer(db, seeded, admin):
    a = _instance(db, seeded)
    db.add(
        InstanceUsage(instance_id=a.id, month=usage.month_key(datetime.now(UTC)), month_in_bytes=GB, month_out_bytes=GB)
    )
    a.cpu_alerted_at = T0
    db.commit()
    db.expire_all()
    p = service.admin_get_user(db, admin, seeded["user"].id)
    assert p["transfer_gb"] == 2.0
    assert p["server_list"][0]["transfer"]["used_gb"] == 2.0
    assert p["server_list"][0]["cpu_alerted_at"].startswith("2026-09-24")
