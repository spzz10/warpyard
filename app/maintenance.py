"""Scheduled maintenance windows (admin: People → Platform).

A window has a start, an end and a message. Members see it coming (banner, and an email when
the admin asks for one). While it is ACTIVE:
  - changes are paused (service.require_writable answers 503), reads keep working;
  - the reconciler stands down — a host that is rebooting must not be read as "every server
    was powered off", which used to flip the whole fleet to Stopped and mail every owner;
  - the scheduled sweeps (backups, nightly restarts, auto-sleep) and owner alert mails wait.
When it ENDS, the post-check compares every server that was running at the start with the
hypervisor: anything not running again is started, and the admins get the tally. If the
hypervisor still isn't answering at the end, the window stays active (up to OVERRUN) and
the check is retried every minute.

Driven by the worker's sweep tick (app/jobs/worker.py) — plain timers, no judgement calls."""

import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import database, mailer, states
from app.config import get_settings
from app.jobs import queue
from app.models import Event, Instance, MaintenanceWindow, User, utcnow

log = logging.getLogger("warpyard.maintenance")

SCHEDULED, ACTIVE, DONE, CANCELLED = "scheduled", "active", "done", "cancelled"
OVERRUN = timedelta(hours=6)  # how long past its end a window waits for the hypervisor
ANNOUNCE_AHEAD = timedelta(days=7)  # an upcoming window shows on the banner this far ahead
CACHE_SECONDS = 30
_cache: tuple[float, dict | None] | None = None


class MaintenanceError(ValueError):
    pass


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=UTC)


def window_json(w: MaintenanceWindow) -> dict:
    return {
        "id": w.id,
        "status": w.status,
        "starts_at": _aware(w.starts_at).isoformat(),
        "ends_at": _aware(w.ends_at).isoformat(),
        "message": w.message or "",
        "notified": w.notified_at is not None,
        "report": w.report,
    }


def active_window(db: Session) -> MaintenanceWindow | None:
    return db.scalar(select(MaintenanceWindow).where(MaintenanceWindow.status == ACTIVE).order_by(MaintenanceWindow.id))


def _banner(db: Session) -> dict | None:
    w = active_window(db)
    if w is None:
        w = db.scalar(
            select(MaintenanceWindow)
            .where(MaintenanceWindow.status == SCHEDULED, MaintenanceWindow.starts_at <= utcnow() + ANNOUNCE_AHEAD)
            .order_by(MaintenanceWindow.starts_at)
        )
    if w is None:
        return None
    return {
        "state": "active" if w.status == ACTIVE else "upcoming",
        "starts": _aware(w.starts_at).strftime("%a %d %b, %H:%M"),
        "ends": _aware(w.ends_at).strftime(
            "%H:%M" if _aware(w.ends_at).date() == _aware(w.starts_at).date() else "%a %d %b, %H:%M"
        ),
        "starts_at": _aware(w.starts_at).isoformat(),
        "ends_at": _aware(w.ends_at).isoformat(),
        "message": w.message or "",
    }


def banner(db: Session | None = None) -> dict | None:
    """The window members should know about right now (cached ~30s; consulted on every page
    and every write). A DB hiccup reads as "no window" rather than breaking the request."""
    global _cache
    now = time.monotonic()
    if _cache is not None and _cache[0] > now:
        return _cache[1]
    try:
        if db is not None:
            value = _banner(db)
        else:
            with database.SessionLocal() as own:
                value = _banner(own)
    except Exception as e:  # noqa: BLE001
        log.warning("maintenance: banner read failed (%s)", e)
        return None
    _cache = (now + CACHE_SECONDS, value)
    return value


def is_active(db: Session | None = None) -> bool:
    b = banner(db)
    return bool(b and b["state"] == "active")


def reset() -> None:
    """Drop the cache (tests, and right after a change in this process)."""
    global _cache
    _cache = None


def list_windows(db: Session, limit: int = 8) -> list[dict]:
    rows = db.scalars(select(MaintenanceWindow).order_by(MaintenanceWindow.starts_at.desc()).limit(limit)).all()
    return [window_json(w) for w in rows]


def _members(db: Session) -> list[str]:
    base = "@" + get_settings().BASE_DOMAIN.lower()
    return [
        u.email
        for u in db.scalars(select(User).where(User.status == "active")).all()
        if not u.email.lower().endswith(base)
    ]


def create(db: Session, admin: User, starts_at: datetime, minutes: int, message: str, notify: bool) -> dict:
    starts_at = _aware(starts_at)
    if starts_at is None or starts_at < utcnow() - timedelta(minutes=5):
        raise MaintenanceError("The start time is in the past (times are UTC).")
    if not 5 <= int(minutes) <= 24 * 60:
        raise MaintenanceError("A window lasts between 5 minutes and 24 hours.")
    if db.scalar(select(MaintenanceWindow.id).where(MaintenanceWindow.status.in_([SCHEDULED, ACTIVE]))):
        raise MaintenanceError("There is already a window scheduled or in progress. Cancel it first.")
    w = MaintenanceWindow(
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=int(minutes)),
        message=(message or "").strip()[:300],
        status=SCHEDULED,
        created_by=admin.id,
    )
    db.add(w)
    db.add(
        Event(
            user_id=admin.id,
            action="maintenance.schedule",
            status="succeeded",
            detail={"starts_at": starts_at.isoformat(), "minutes": int(minutes)},
        )
    )
    db.commit()
    reset()
    if notify:
        sent = sum(1 for to in _members(db) if mailer.send_maintenance_notice(to, w.starts_at, w.ends_at, w.message))
        w.notified_at = utcnow()
        db.commit()
        log.info("maintenance window %s announced to %d member(s)", w.id, sent)
    return window_json(w)


def cancel(db: Session, admin: User, window_id: int, px=None) -> dict:
    """Cancel a scheduled window, or end an active one now (its post-check runs right away)."""
    w = db.get(MaintenanceWindow, window_id)
    if w is None or w.status not in (SCHEDULED, ACTIVE):
        raise MaintenanceError("No such window, or it is already over.")
    if w.status == SCHEDULED:
        w.status = CANCELLED
        db.add(Event(user_id=admin.id, action="maintenance.cancel", status="succeeded", detail={"id": w.id}))
        db.commit()
    else:
        _finish(db, w, px, forced=True)
    reset()
    return window_json(w)


def _start(db: Session, w: MaintenanceWindow) -> None:
    running = db.scalars(select(Instance.id).where(Instance.status == states.RUNNING)).all()
    w.status, w.expected = ACTIVE, list(running)
    db.add(Event(action="maintenance.start", status="succeeded", detail={"id": w.id, "running": len(running)}))
    db.commit()
    reset()
    log.info("maintenance window %s started (%d servers running)", w.id, len(running))


def _finish(db: Session, w: MaintenanceWindow, px=None, *, forced: bool = False, now: datetime | None = None) -> bool:
    """The post-check. False = the hypervisor isn't answering yet and the window stays open."""
    from app.proxmox import ProxmoxClient, ProxmoxError

    report = {"expected": len(w.expected or []), "running": 0, "restarted": [], "skipped": [], "unreachable": False}
    try:
        px = px or ProxmoxClient("power")
        instances = db.scalars(select(Instance).where(Instance.id.in_(w.expected or [0]))).all()
        for i in instances:
            if i.status != states.RUNNING or i.vmid is None:
                report["skipped"].append(i.label)  # destroyed, or changed by a job that was already in flight
                continue
            if px.vm_status(i.vmid, vt=i.virt).get("status") == "running":
                report["running"] += 1
                continue
            # it was running when the window opened and isn't now: bring it back
            i.status = states.STOPPED
            queue.enqueue(db, "instance.start", instance_id=i.id)
            db.add(
                Event(
                    instance_id=i.id,
                    user_id=i.user_id,
                    action="maintenance.restart",
                    status="started",
                    detail={"window": w.id},
                )
            )
            report["restarted"].append(i.label)
    except (ProxmoxError, OSError) as e:
        db.rollback()
        overdue = (now or utcnow()) - _aware(w.ends_at) > OVERRUN
        if not (forced or overdue):
            log.warning("maintenance window %s: hypervisor not answering, post-check will retry (%s)", w.id, e)
            return False
        report = {"expected": len(w.expected or []), "running": 0, "restarted": [], "skipped": [], "unreachable": True}
    w.status, w.report = DONE, report
    if forced:
        w.ends_at = utcnow()
    db.add(Event(action="maintenance.end", status="succeeded", detail={"id": w.id, **report}))
    db.commit()
    reset()
    base = "@" + get_settings().BASE_DOMAIN.lower()
    for admin in db.scalars(select(User).where(User.is_admin.is_(True))).all():
        if not admin.email.lower().endswith(base):
            mailer.send_maintenance_report(admin.email, report)
    log.info("maintenance window %s ended: %s", w.id, report)
    return True


def tick(db: Session, now: datetime | None = None, px=None) -> None:
    """Open a window whose time has come; close one whose time is up. Called every sweep."""
    now = now or utcnow()
    for w in db.scalars(select(MaintenanceWindow).where(MaintenanceWindow.status.in_([SCHEDULED, ACTIVE]))).all():
        if w.status == SCHEDULED and _aware(w.starts_at) <= now:
            _start(db, w)
        if w.status == ACTIVE and _aware(w.ends_at) <= now:
            _finish(db, w, px, now=now)
