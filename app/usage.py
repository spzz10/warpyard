"""Usage accounting: monthly transfer against the plan allowance + sustained-CPU detection.

Runs inside the reconciler pass (`sample_fleet`), fed by ONE `cluster_vms()` call for the whole
fleet. Per non-terminal instance it turns the hypervisor's cumulative netin/netout counters into
a delta (a counter that went backwards was reset by a reboot: the new reading is the delta),
adds it to the calendar-month (UTC) totals on `InstanceUsage`, and writes one `UsageSample` row
(delta bytes + cpu fraction while running). Samples older than RETENTION_DAYS are pruned in
the same pass.

Transfer = in + out. At >= 80% and >= 100% of Plan.transfer_gb the owner and the admins get one
email per threshold per month (markers hold the month they fired in). TRANSFER_CAP_ACTION =
"throttle" additionally drops the NIC to TRANSFER_THROTTLE_MBPS at 100% via an `instance.nic_rate`
job and restores the plan rate when the pass first runs in a new month.

CPU: a RUNNING instance whose average utilisation of its allocated cores over the last
CPU_ALERT_HOURS is >= CPU_ALERT_PCT, with at least COVERAGE of the expected samples present,
gets one owner + admin email, then nothing for CPU_ALERT_COOLDOWN_HOURS (Instance.cpu_alerted_at).
Alert only — no automatic action. docs/USAGE.md has the operator view."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import mailer, states
from app.config import get_settings
from app.jobs import queue
from app.models import Event, Instance, InstanceUsage, UsageSample, User, utcnow

log = logging.getLogger("warpyard.usage")

RETENTION_DAYS = 62  # samples older than this are pruned every pass (two months of history)
COVERAGE = 0.8  # the CPU window must hold at least this fraction of the expected samples
GB = 1024**3  # binary, matching the metrics charts and the Host page
JOB_NIC_RATE = "instance.nic_rate"


def month_key(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m")


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)  # sqlite round-trips naive
    return dt


def _delta(last: float | None, current: float) -> float:
    """Bytes moved since the last reading. First reading = nothing to count yet; a reading
    below the last one means the counter restarted (reboot), so the new value IS the delta."""
    if last is None:
        return 0.0
    d = current - last
    return current if d < 0 else d


def apply_counters(u: InstanceUsage, netin: float, netout: float, now: datetime) -> tuple[float, float]:
    """Fold one raw counter reading into the usage row: month rollover, delta math, running
    totals. Returns (in_delta, out_delta) — what the UsageSample row for this pass records."""
    month = month_key(now)
    if u.month != month:
        u.month, u.month_in_bytes, u.month_out_bytes = month, 0.0, 0.0
    din, dout = _delta(u.last_netin, netin), _delta(u.last_netout, netout)
    u.last_netin, u.last_netout, u.last_sampled_at = netin, netout, now
    u.month_in_bytes += din
    u.month_out_bytes += dout
    return din, dout


def transfer_json(i: Instance, now: datetime | None = None) -> dict:
    """This month's transfer for server_json / the server page. Totals from an older month
    (the instance has not been sampled since the rollover) count as zero for the new month."""
    month = month_key(now or utcnow())
    u = i.usage
    live = u is not None and u.month == month
    in_b = u.month_in_bytes if live else 0.0
    out_b = u.month_out_bytes if live else 0.0
    used = in_b + out_b
    allowance = i.plan.transfer_gb
    return {
        "month": month,
        "used_gb": round(used / GB, 1),
        "in_gb": round(in_b / GB, 1),
        "out_gb": round(out_b / GB, 1),
        "allowance_gb": allowance,
        "pct": round(used / (allowance * GB) * 100) if allowance > 0 else None,
        "throttled": bool(live and u.throttled_month == month),
    }


def clear_throttle_marker(i: Instance) -> None:
    """A handler just applied the PLAN rate to the NIC (create/rebuild/resize). Drop the marker
    so the next pass re-throttles only if the instance is still over 100% — a resize onto a
    bigger allowance lifts the cap by itself."""
    if i.usage is not None and i.usage.throttled_month:
        i.usage.throttled_month = None


def _enqueue_rate(db: Session, i: Instance, rate_mbps: int, reason: str) -> bool:
    """One mutating job per instance: a conflict just means "try again next pass"."""
    try:
        queue.enqueue(db, JOB_NIC_RATE, instance_id=i.id, payload={"rate_mbps": rate_mbps, "reason": reason})
    except queue.JobConflict:
        return False
    db.add(
        Event(
            user_id=i.user_id,
            instance_id=i.id,
            action=f"usage.{reason}",
            status="started",
            detail={"rate_mbps": rate_mbps},
        )
    )
    return True


def _cpu_offenders(db: Session, instances: list[Instance], now: datetime) -> list[tuple[Instance, float, int]]:
    """RUNNING instances whose CPU window is both full enough and hot enough, and not in
    cooldown. One grouped query for the fleet."""
    s = get_settings()
    running = {i.id: i for i in instances if i.status == states.RUNNING}
    if not running:
        return []
    since = now - timedelta(hours=s.CPU_ALERT_HOURS)
    expected = s.CPU_ALERT_HOURS * 3600 / max(1, s.RECONCILER_INTERVAL_SECONDS)
    cooldown = timedelta(hours=s.CPU_ALERT_COOLDOWN_HOURS)
    q = (
        select(UsageSample.instance_id, func.count(UsageSample.cpu), func.avg(UsageSample.cpu))
        .where(UsageSample.instance_id.in_(running), UsageSample.sampled_at >= since, UsageSample.cpu.isnot(None))
        .group_by(UsageSample.instance_id)
    )
    out = []
    for iid, n, avg in db.execute(q):
        i = running[iid]
        if n < COVERAGE * expected or avg is None or avg * 100 < s.CPU_ALERT_PCT:
            continue
        last = _aware(i.cpu_alerted_at)
        if last is not None and now - last < cooldown:
            continue
        out.append((i, avg * 100, n))
    return out


def sample_fleet(db: Session, px, now: datetime | None = None) -> dict:
    """The reconciler's usage pass. Raises ProxmoxError (or whatever cluster_vms raises) BEFORE
    touching the DB, so the caller can skip the pass cleanly. Emails go out after the commit."""
    s = get_settings()
    now = now or utcnow()
    month = month_key(now)
    rows = {r["vmid"]: r for r in px.cluster_vms() if r.get("vmid") is not None}

    instances = db.scalars(select(Instance).where(Instance.status.notin_(states.TERMINAL_STATES))).all()
    alerts: list[tuple[str, Instance, dict]] = []
    summary = {"sampled": 0, "alerts": 0, "throttled": 0, "restored": 0}

    for i in instances:
        u = i.usage
        # month rollover: a NIC capped last month goes back to the plan rate
        stale_throttle = u is not None and u.throttled_month and u.throttled_month != month
        if stale_throttle and _enqueue_rate(db, i, i.plan.net_mbps, "restore-rate"):
            u.throttled_month = None
            summary["restored"] += 1
        row = rows.get(i.vmid) if i.vmid is not None else None
        if row is None:
            continue
        if u is None:
            u = InstanceUsage(instance_id=i.id, month=month, month_in_bytes=0.0, month_out_bytes=0.0)
            u.instance = i
            db.add(u)
        din, dout = apply_counters(u, float(row.get("netin") or 0), float(row.get("netout") or 0), now)
        cpu = row.get("cpu") if row.get("status") == "running" else None
        cpu = float(cpu) if isinstance(cpu, int | float) and not isinstance(cpu, bool) else None
        db.add(UsageSample(instance_id=i.id, netin_bytes=din, netout_bytes=dout, cpu=cpu, sampled_at=now))
        summary["sampled"] += 1

        allowance = i.plan.transfer_gb
        if allowance <= 0:
            continue  # 0 = unmetered
        used = u.month_in_bytes + u.month_out_bytes
        pct = used / (allowance * GB) * 100
        facts = {
            "month": month,
            "used_gb": round(used / GB, 1),
            "allowance_gb": allowance,
            "action": s.TRANSFER_CAP_ACTION,
            "throttle_mbps": s.TRANSFER_THROTTLE_MBPS,
        }
        if pct >= 100 and u.alerted_100_month != month:
            # crossing both thresholds in one pass sends the 100% notice only
            u.alerted_100_month = u.alerted_80_month = month
            alerts.append(("transfer-100", i, facts))
        elif pct >= 80 and u.alerted_80_month != month:
            u.alerted_80_month = month
            alerts.append(("transfer-80", i, facts))
        want_throttle = pct >= 100 and s.TRANSFER_CAP_ACTION == "throttle" and u.throttled_month != month
        if want_throttle and _enqueue_rate(db, i, s.TRANSFER_THROTTLE_MBPS, "throttle"):
            u.throttled_month = month
            summary["throttled"] += 1

    for i, avg_pct, n in _cpu_offenders(db, instances, now):
        i.cpu_alerted_at = now
        alerts.append(("cpu", i, {"hours": s.CPU_ALERT_HOURS, "avg_pct": round(avg_pct), "samples": n}))

    for kind, i, facts in alerts:
        db.add(Event(user_id=i.user_id, instance_id=i.id, action=f"usage.{kind}", status="flagged", detail=facts))
    db.execute(delete(UsageSample).where(UsageSample.sampled_at < now - timedelta(days=RETENTION_DAYS)))
    db.commit()

    # mail after the commit: a send failure can't roll the markers back (so the worst case is
    # a lost notice, never a repeated one)
    if alerts:
        admins = [u.email for u in db.scalars(select(User).where(User.is_admin.is_(True)))]
        for kind, i, facts in alerts:
            owner = i.user.email
            mailer.send_usage_alert(owner, i.label, i.hostname or "", kind, server_id=i.id, **facts)
            for a in admins:
                if a.lower() != owner.lower():
                    mailer.send_usage_alert(
                        a, i.label, i.hostname or "", kind, server_id=i.id, admin_copy=True, owner=owner, **facts
                    )
            log.warning("usage alert %s: instance %s (%s) %s", kind, i.id, i.label, facts)
    summary["alerts"] = len(alerts)
    return summary
