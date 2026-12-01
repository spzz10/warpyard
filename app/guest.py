"""Stats a server reports about itself: memory really in use and how full its disks are.

The hypervisor can't see either (it sees the VM's whole RAM as "used" once the page cache has
warmed up, and nothing at all about filesystems), so an opt-in add-on (`setup.sh stats`) runs a
tiny script on the server that posts a report every minute. Nothing reaches INTO the server:
the control plane only ever receives.

The report is authenticated by a per-server token derived from the signing secret, so it is
never stored and stays the same across a rebuild. It only lets the holder post numbers for
that one server, and the report must also name the server's own hostname, which stops a clone
made from an image of it (same token on disk, different name) from overwriting the original.

A disk at DISK_ALERT_PCT or more sends the owner one email; the alert re-arms once every disk
is back under DISK_CLEAR_PCT."""

import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import states
from app.config import session_secret
from app.models import Event, GuestSample, Instance, utcnow

PREFIX = "wyg"
MIN_INTERVAL = 30  # seconds; reports arriving faster are dropped
LIVE_SECONDS = 300  # no report for this long = "not reporting"
RETENTION_DAYS = 8  # a week of charts plus slack
DISK_ALERT_PCT = 90
DISK_CLEAR_PCT = 85
MIN_DISK_BYTES = 200 * 1024**2  # smaller filesystems (EFI, tiny scratch mounts) are ignored
MAX_DISKS = 8
MAX_BODY = 8192
SPANS = {"hour": (3600, 120), "day": (86400, 480), "week": (604800, 3360)}  # window, bucket (seconds)
_MOUNT_RE = re.compile(r"^/[A-Za-z0-9._/@+:-]{0,63}$")
_BIG = 2**53


class GuestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _mac(instance_id: int) -> str:
    msg = f"guest-agent:v1:{instance_id}".encode()
    return hmac.new(session_secret().encode(), msg, hashlib.sha256).hexdigest()[:40]


def token_for(instance: Instance) -> str:
    return f"{PREFIX}_{instance.id}_{_mac(instance.id)}"


def instance_id_from_token(token: str) -> int | None:
    m = re.fullmatch(rf"{PREFIX}_(\d{{1,10}})_([0-9a-f]{{40}})", token or "")
    if not m or not hmac.compare_digest(m.group(2), _mac(int(m.group(1)))):
        return None
    return int(m.group(1))


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=UTC)


def _int(v, top: int = _BIG) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or v != v or v < 0 or v > top:
        return None
    return int(v)


def clean_report(raw) -> dict:
    """The trusted shape of a report, or GuestError(422). Unknown keys are dropped."""
    if not isinstance(raw, dict):
        raise GuestError(422, "report must be a JSON object")
    total, avail = _int(raw.get("mem_total")), _int(raw.get("mem_avail"))
    if not total or avail is None or avail > total:
        raise GuestError(422, "mem_total and mem_avail are required")
    disks = []
    for d in raw.get("disks") if isinstance(raw.get("disks"), list) else []:
        if not isinstance(d, dict) or len(disks) >= MAX_DISKS:
            continue
        mount = d.get("mount")
        used, free = _int(d.get("used")), _int(d.get("avail"))
        if not isinstance(mount, str) or not _MOUNT_RE.match(mount) or used is None or free is None:
            continue
        if used + free < MIN_DISK_BYTES or any(x["mount"] == mount for x in disks):
            continue
        disks.append({"mount": mount, "used": used, "avail": free})
    load = raw.get("load1")
    load = round(float(load), 2) if _int(load, 100000) is not None else None
    swap_total, swap_free = _int(raw.get("swap_total")) or 0, _int(raw.get("swap_free")) or 0
    return {
        "mem_total": total,
        "mem_avail": avail,
        "swap_total": swap_total,
        "swap_free": min(swap_free, swap_total),
        "load1": load,
        "cpus": _int(raw.get("cpus"), 4096),
        "uptime": _int(raw.get("uptime")),
        "disks": disks,
    }


def _pct(used: int, avail: int) -> float:
    return round(used / (used + avail) * 100, 1) if used + avail > 0 else 0.0


def _main_disk(disks: list[dict]) -> dict | None:
    """The filesystem the disk chart follows: the root one, else the largest."""
    if not disks:
        return None
    root = next((d for d in disks if d["mount"] == "/"), None)
    return root or max(disks, key=lambda d: d["used"] + d["avail"])


def ingest(db: Session, token: str, raw, now: datetime | None = None) -> dict:
    """Store one report. Returns {"stored": bool, "alert": dict | None}; `alert` is set when
    this report is the one that crossed the disk threshold (the caller sends the email)."""
    now = now or utcnow()
    iid = instance_id_from_token(token)
    inst = db.get(Instance, iid) if iid is not None else None
    if inst is None or inst.status in states.TERMINAL_STATES:
        raise GuestError(401, "unknown token")
    host = raw.get("host") if isinstance(raw, dict) else None
    if not isinstance(host, str) or host.strip().lower() != inst.label.lower():
        raise GuestError(403, "this token belongs to a different server")
    seen = _aware(inst.guest_seen_at)
    if seen is not None and 0 <= (now - seen).total_seconds() < MIN_INTERVAL:
        return {"stored": False, "alert": None}
    rep = clean_report(raw)
    inst.guest_seen_at = now
    inst.guest_report = rep
    main = _main_disk(rep["disks"])
    db.add(
        GuestSample(
            instance_id=inst.id,
            sampled_at=now,
            mem_used=rep["mem_total"] - rep["mem_avail"],
            mem_total=rep["mem_total"],
            disk_used=main["used"] if main else None,
            disk_total=main["used"] + main["avail"] if main else None,
            load1=rep["load1"],
        )
    )
    alert = None
    worst = max(rep["disks"], key=lambda d: _pct(d["used"], d["avail"]), default=None)
    worst_pct = _pct(worst["used"], worst["avail"]) if worst else 0.0
    if worst and worst_pct >= DISK_ALERT_PCT and inst.guest_disk_alerted_at is None:
        inst.guest_disk_alerted_at = now
        alert = {"mount": worst["mount"], "pct": round(worst_pct), "used": worst["used"], "avail": worst["avail"]}
        db.add(
            Event(user_id=inst.user_id, instance_id=inst.id, action="guest.disk-full", status="flagged", detail=alert)
        )
    elif inst.guest_disk_alerted_at is not None and worst_pct < DISK_CLEAR_PCT:
        inst.guest_disk_alerted_at = None
    db.commit()
    if alert:
        alert.update(to=inst.user.email, label=inst.label, hostname=inst.hostname or "", server_id=inst.id)
    return {"stored": True, "alert": alert}


def _gb(n: int) -> str:
    return f"{n / 1024**3:.1f} GB"


def alert_detail(alert: dict) -> str:
    total = alert["used"] + alert["avail"]
    return f"{alert['mount']} is {alert['pct']}% full ({_gb(alert['used'])} of {_gb(total)} used, {_gb(alert['avail'])} free)"


def status(instance: Instance, now: datetime | None = None) -> dict:
    """What the server last said about itself, for the page / API. `installed` is False until
    the first report; `live` goes False when reports stop (powered off, rebuilt, removed)."""
    now = now or utcnow()
    seen = _aware(instance.guest_seen_at)
    rep = instance.guest_report if isinstance(instance.guest_report, dict) else None
    if seen is None or not rep:
        return {"installed": False, "live": False, "seen_at": None}
    disks = [
        {
            "mount": d["mount"],
            "used": d["used"],
            "total": d["used"] + d["avail"],
            "free": d["avail"],
            "pct": _pct(d["used"], d["avail"]),
        }
        for d in rep.get("disks", [])
    ]
    mem_used = rep["mem_total"] - rep["mem_avail"]
    return {
        "installed": True,
        "live": (now - seen).total_seconds() < LIVE_SECONDS,
        "seen_at": seen.isoformat(),
        "memory": {"used": mem_used, "total": rep["mem_total"], "pct": round(mem_used / rep["mem_total"] * 100, 1)},
        "swap": {"used": rep["swap_total"] - rep["swap_free"], "total": rep["swap_total"]},
        "load1": rep.get("load1"),
        "cpus": rep.get("cpus"),
        "uptime": rep.get("uptime"),
        "disks": disks,
        "disk_alert": instance.guest_disk_alerted_at is not None,
        "disk_alert_pct": DISK_ALERT_PCT,
    }


def series(db: Session, instance: Instance, timeframe: str = "hour", now: datetime | None = None) -> dict:
    """Chart-ready history: one point per bucket across the whole window, nulls where the server
    sent nothing (so downtime shows as a gap, the same way the host charts do)."""
    if timeframe not in SPANS:
        raise ValueError(f"timeframe must be one of {', '.join(SPANS)}")
    now = now or utcnow()
    span, bucket = SPANS[timeframe]
    end = int(now.timestamp()) // bucket * bucket + bucket
    start = end - span
    rows = db.execute(
        select(
            GuestSample.sampled_at,
            GuestSample.mem_used,
            GuestSample.mem_total,
            GuestSample.disk_used,
            GuestSample.disk_total,
            GuestSample.load1,
        ).where(
            GuestSample.instance_id == instance.id,
            GuestSample.sampled_at >= datetime.fromtimestamp(start, UTC),
        )
    ).all()
    acc: dict[int, list] = {}
    for at, mem, maxmem, disk, maxdisk, load in rows:
        slot = (int(_aware(at).timestamp()) - start) // bucket
        if 0 <= slot < span // bucket:
            acc.setdefault(slot, []).append((mem, maxmem, disk, maxdisk, load))
    keys = ("mem", "maxmem", "disk", "maxdisk", "load")
    points = []
    for slot in range(span // bucket):
        p: dict = {"t": start + slot * bucket}
        got = acc.get(slot, [])
        for n, key in enumerate(keys):
            vals = [g[n] for g in got if g[n] is not None]
            p[key] = (
                (round(sum(vals) / len(vals), 2) if key == "load" else int(sum(vals) / len(vals))) if vals else None
            )
        points.append(p)
    last = next((p for p in reversed(points) if p["mem"] is not None), None)
    return {"timeframe": timeframe, "points": points, "now": last, "agent": status(instance, now)}


def prune(db: Session, now: datetime | None = None) -> int:
    cutoff = (now or utcnow()) - timedelta(days=RETENTION_DAYS)
    n = db.execute(delete(GuestSample).where(GuestSample.sampled_at < cutoff)).rowcount
    db.commit()
    return n or 0
