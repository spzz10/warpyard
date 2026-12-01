"""Host-aware admission control: refuse a create (or an upsize) that would commit more RAM
or vCPU than the hypervisor can honour.

Committed = the PLAN sizes of every non-terminal instance (stopped ones too — a stopped
guest can be booted any time and must fit when it is), never live usage. Capacity = the
node's totals from Proxmox `node_status`, minus a fixed RAM reserve for the host OS and ZFS
ARC, times the configured overcommit ratios (app/config.py).

Disk is checked against REAL pool usage instead (tenant disks are thin ZFS clones, so plan
sizes wildly overstate it): a create/upsize is refused when the pool's current fill plus the
new disk (worst case: fully written) would pass DISK_MAX_FILL of POOL_STORAGE.

The node read is cached for 60s so page loads and creates don't hammer PVE, and the check
FAILS OPEN: if the hypervisor can't be reached for the capacity read we log and admit —
a metrics hiccup must never block a create."""

import logging
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import states
from app.config import get_settings
from app.models import Instance, Plan
from app.proxmox import ProxmoxClient, ProxmoxError

log = logging.getLogger("warpyard.capacity")

CACHE_SECONDS = 60
_cache: tuple[float, dict | None] = (0.0, None)


def _pool_gb(px: ProxmoxClient) -> dict:
    """{"pool_total_gb", "pool_used_gb"} of POOL_STORAGE, or {} when it can't be read (the
    disk check then fails open on its own, without skipping the RAM/vCPU check)."""
    name = get_settings().POOL_STORAGE
    try:
        st = next((s for s in px.node_storage() if s.get("storage") == name), None) or {}
        total, used = int(st.get("total") or 0), int(st.get("used") or 0)
    except (ProxmoxError, TypeError, ValueError) as e:
        log.warning("capacity: can't read storage %s, admitting without a disk check (%s)", name, e)
        return {}
    if not total:
        log.warning("capacity: storage %s has no size, admitting without a disk check", name)
        return {}
    return {"pool_total_gb": total / 1024**3, "pool_used_gb": used / 1024**3}


def host_totals() -> dict | None:
    """{"vcpus": n, "memory_mb": m} (+ "pool_total_gb"/"pool_used_gb" when the tenant pool is
    readable) for the node, cached 60s. None = unknown (unreachable or a payload without the
    totals) — callers treat None as "admit"."""
    global _cache
    now = time.monotonic()
    if _cache[0] > now:
        return _cache[1]
    totals = None
    try:
        px = ProxmoxClient("power")
        st = px.node_status() or {}
        cpus = int((st.get("cpuinfo") or {}).get("cpus") or 0)
        mem_bytes = int((st.get("memory") or {}).get("total") or 0)
    except (ProxmoxError, TypeError, ValueError) as e:
        log.warning("capacity: hypervisor unreachable, admitting without a capacity check (%s)", e)
    else:
        if cpus and mem_bytes:
            totals = {"vcpus": cpus, "memory_mb": mem_bytes // (1024 * 1024)} | _pool_gb(px)
        else:
            log.warning("capacity: node_status has no cpu/memory totals, admitting without a capacity check")
    # a failure is cached too: a down hypervisor shouldn't be re-probed on every create
    _cache = (now + CACHE_SECONDS, totals)
    return totals


def committed(db: Session, exclude_instance_id: int | None = None) -> dict:
    """Plan-size sum of every non-terminal instance (optionally minus one — the instance
    being resized, whose current plan is about to be replaced)."""
    q = (
        select(Plan.vcpus, Plan.memory_mb)
        .join(Instance, Instance.plan_id == Plan.id)
        .where(Instance.status.notin_(states.TERMINAL_STATES))
    )
    if exclude_instance_id is not None:
        q = q.where(Instance.id != exclude_instance_id)
    rows = db.execute(q).all()
    return {"vcpus": sum(r[0] for r in rows), "memory_mb": sum(r[1] for r in rows)}


def available(db: Session, exclude_instance_id: int | None = None) -> dict | None:
    """What's left to hand out: {"vcpus", "memory_mb"} (may go negative when oversubscribed
    by hand), plus the usable totals, plus "disk_gb" (pool headroom below DISK_MAX_FILL; None
    when the pool is unreadable). None when the node's capacity is unknown."""
    totals = host_totals()
    if totals is None:
        return None
    s = get_settings()
    usable_vcpus = int(totals["vcpus"] * s.VCPU_OVERCOMMIT)
    usable_mem = int((totals["memory_mb"] - s.HOST_RAM_RESERVE_GB * 1024) * s.RAM_OVERCOMMIT)
    used = committed(db, exclude_instance_id)
    return {
        "vcpus": usable_vcpus - used["vcpus"],
        "memory_mb": usable_mem - used["memory_mb"],
        "usable_vcpus": usable_vcpus,
        "usable_memory_mb": usable_mem,
        "disk_gb": (
            int(totals["pool_total_gb"] * s.DISK_MAX_FILL - totals["pool_used_gb"])
            if "pool_total_gb" in totals
            else None
        ),
    }


def plan_fits(avail: dict, plan: Plan, disk_need_gb: int | None = None) -> bool:
    """`plan` against an available() result. disk_need_gb = new disk it may write (default
    the whole plan disk; a resize passes only the growth)."""
    need = plan.disk_gb if disk_need_gb is None else disk_need_gb
    return (
        plan.vcpus <= avail["vcpus"]
        and plan.memory_mb <= avail["memory_mb"]
        and (avail["disk_gb"] is None or need <= avail["disk_gb"])
    )


def fits(db: Session, plan: Plan, exclude_instance_id: int | None = None) -> bool:
    """Would `plan` fit on the node right now? True when capacity is unknown (fail open)."""
    avail = available(db, exclude_instance_id)
    if avail is None:
        return True
    need = plan.disk_gb
    if exclude_instance_id is not None:  # a resize: the current disk already exists on the pool
        cur = db.scalar(
            select(Plan.disk_gb).join(Instance, Instance.plan_id == Plan.id).where(Instance.id == exclude_instance_id)
        )
        need = max(plan.disk_gb - (cur or 0), 0)
    return plan_fits(avail, plan, need)


def reset() -> None:
    """Drop the cached node read (tests)."""
    global _cache
    _cache = (0.0, None)
