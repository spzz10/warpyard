"""Scale-to-zero: sleep idle servers, wake them on the first web visit.

Opt-in per server (`Instance.autosleep_days`, 1-30; 0 = off). The worker calls
`schedule_due_sleeps` about once an hour: a running, opted-in server whose last
autosleep_days of hypervisor RRD metrics show no real traffic or CPU is put to sleep
through the normal power path (`instance.sleep` = graceful shutdown that lands in
`sleeping`, not `stopped`). The edge then renders that server's hostnames as a
"waking up…" page that hits `GET /edge/wake`, which enqueues `instance.wake`
(start + readiness gate); once the OS answers, the route flips back to the VM.

Idle = over the window: avg(netin+netout) < AUTOSLEEP_NET_BPS AND max(cpu%) < AUTOSLEEP_CPU_PCT,
with the server up for (nearly) the whole window — a server that was woken (or created)
recently has no history to judge and stays up until it does. Never slept: game servers
with players online, servers younger than the window, servers with a job in flight."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import gamequery, states, vmstats
from app.config import get_settings
from app.jobs import queue
from app.jobs.queue import ACTIVE_JOB_STATUSES
from app.models import Event, Instance, Job, utcnow

log = logging.getLogger("warpyard.autosleep")

MIN_DAYS, MAX_DAYS = 1, 30
# the window must be (almost) fully covered by live samples: the first live point must land
# in the leading COVERAGE_SLACK of the window and at most GAP_FRACTION of samples may be gaps
COVERAGE_SLACK = 0.10
GAP_FRACTION = 0.10


def idle_stats(points: list[dict], days: int, now: datetime | None = None) -> dict | None:
    """Reduce shaped rrd points (vmstats.points) to the idle decision inputs over the last
    `days`: {avg_net_bps, max_cpu_pct, samples, gaps}. None = not enough history to judge
    (no live samples, server up for only part of the window, or too many gaps)."""
    now_ts = (now or datetime.now(UTC)).timestamp()
    start = now_ts - days * 86400
    window = [p for p in points if p["t"] >= start]
    live = [p for p in window if p["cpu"] is not None]
    if not live:
        return None
    if live[0]["t"] > start + days * 86400 * COVERAGE_SLACK:
        return None  # came up (or was woken) partway through the window
    gaps = len(window) - len(live)
    if gaps / len(window) > GAP_FRACTION:
        return None
    net = [(p["netin"] or 0.0) + (p["netout"] or 0.0) for p in live]
    return {
        "avg_net_bps": round(sum(net) / len(net), 1),
        "max_cpu_pct": max(p["cpu"] for p in live),
        "samples": len(live),
        "gaps": gaps,
    }


def _timeframe(days: int) -> str:
    # PVE rrd: week ≈ 7 days of 30-min buckets, month ≈ 30 days of 2-h buckets
    return "week" if days <= 7 else "month"


def is_idle(instance: Instance, now: datetime | None = None) -> tuple[bool, dict | None]:
    """(idle?, stats) for one running server per the thresholds in settings."""
    s = get_settings()
    days = int(instance.autosleep_days or 0)
    pts = vmstats.points(instance.vmid, _timeframe(days), virt=instance.virt)
    stats = idle_stats(pts, days, now)
    if stats is None:
        return False, None
    idle = stats["avg_net_bps"] < s.AUTOSLEEP_NET_BPS and stats["max_cpu_pct"] < s.AUTOSLEEP_CPU_PCT
    return idle, stats


def _players_online(i: Instance) -> bool:
    from app import service  # lazy: service imports this module

    game_maps = service._image_maps(i)
    if not game_maps:
        return False
    host = i.hostname or get_settings().EDGE_HOST
    qm = service._players_query_map(i.image.slug, game_maps)
    players = gamequery.players_for_slug(i.image.slug, host, qm.public_port)
    return bool(players and players.get("online", 0) > 0)


def schedule_due_sleeps(db: Session) -> int:
    """Enqueue instance.sleep for every opted-in running server that has been idle for its
    whole window. Called periodically by the worker (~hourly). A metrics failure for one
    server never wedges the sweep."""
    from app.proxmox import ProxmoxError

    now = utcnow()
    candidates = db.scalars(
        select(Instance).where(
            Instance.autosleep_days > 0,
            Instance.status == states.RUNNING,
            Instance.vmid.isnot(None),
        )
    ).all()
    n = 0
    for i in candidates:
        days = int(i.autosleep_days)
        created = i.created_at if i.created_at.tzinfo else i.created_at.replace(tzinfo=UTC)  # sqlite: naive
        if now - created < timedelta(days=days):
            continue  # younger than its own window
        busy = db.scalar(select(Job.id).where(Job.instance_id == i.id, Job.status.in_(ACTIVE_JOB_STATUSES)).limit(1))
        if busy is not None:
            continue
        if _players_online(i):
            continue
        try:
            idle, stats = is_idle(i, now)
        except (ProxmoxError, ValueError) as e:
            log.warning("autosleep: metrics unavailable for instance %s: %s", i.id, e)
            continue
        if not idle:
            continue
        try:
            queue.enqueue(db, "instance.sleep", instance_id=i.id)
        except queue.JobConflict:
            continue
        db.add(
            Event(
                user_id=i.user_id,
                instance_id=i.id,
                action="instance.autosleep",
                status="started",
                detail={"via": "schedule", "days": days, **(stats or {})},
            )
        )
        n += 1
    if n:
        db.commit()
    return n


def waking(i: Instance) -> bool:
    """True while a slept server is on its way back up (slept_at is cleared at running)."""
    return i.slept_at is not None and i.status in (states.STARTING, states.BOOTING)


def wake(db: Session, i: Instance, via: str = "visit") -> bool:
    """Enqueue the wake job for a sleeping server. Idempotent: False (no-op) when it is
    already waking or not asleep. Caller commits."""
    if i.status != states.SLEEPING:
        return False
    try:
        queue.enqueue(db, "instance.wake", instance_id=i.id)
    except queue.JobConflict:
        return False
    db.add(Event(user_id=i.user_id, instance_id=i.id, action="instance.wake", status="started", detail={"via": via}))
    return True
