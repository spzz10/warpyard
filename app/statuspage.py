"""What the control plane contributes to the public status page (status.<base domain>).

The page itself is served by the EDGE, from its own disk, and the edge agent writes the data
behind it — so it stays up, and says so, exactly when this control plane (or the home link
it sits behind) is down. The agent watches the control plane from outside; this module adds
the two things only the control plane knows: whether the hypervisor answers, and the
maintenance windows. Sent with every /edge/routes poll (app/routes/edge.py)."""

import logging
import threading
import time
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import maintenance, states
from app.models import Instance, MaintenanceWindow, utcnow

log = logging.getLogger("warpyard.statuspage")

HYPERVISOR_TTL = 45  # seconds between hypervisor probes
_hv = {"ok": None, "at": 0.0, "busy": False}
_lock = threading.Lock()


def _probe() -> None:
    from app.proxmox import ProxmoxClient

    ok = False
    try:
        ProxmoxClient("power").node_status()
        ok = True
    except Exception as e:  # noqa: BLE001 — any failure to answer is "not answering"
        log.info("status: hypervisor probe failed (%s)", e)
    with _lock:
        _hv.update(ok=ok, at=time.monotonic(), busy=False)


def hypervisor_ok() -> bool | None:
    """Last known answer (None until the first probe returns). Never blocks: a probe that is
    due runs on its own thread, because a dead hypervisor takes its whole timeout to say so
    and the edge's poll must not wait for it."""
    with _lock:
        due = not _hv["busy"] and time.monotonic() - _hv["at"] > HYPERVISOR_TTL
        if due:
            _hv["busy"] = True
    if due:
        threading.Thread(target=_probe, name="status-hypervisor", daemon=True).start()
    return _hv["ok"]


def reset() -> None:
    with _lock:
        _hv.update(ok=None, at=0.0, busy=False)


def _window(w: MaintenanceWindow) -> dict:
    j = maintenance.window_json(w)
    return {"status": j["status"], "starts_at": j["starts_at"], "ends_at": j["ends_at"], "message": j["message"]}


def payload(db: Session) -> dict:
    """`hypervisor` and `maintenance` end up on the public page as they are (one boolean, the
    announced windows — no names, counts or addresses)."""
    since = utcnow() - timedelta(days=14)
    rows = db.scalars(
        select(MaintenanceWindow)
        .where(
            MaintenanceWindow.status.in_([maintenance.SCHEDULED, maintenance.ACTIVE, maintenance.DONE]),
            MaintenanceWindow.ends_at >= since,
        )
        .order_by(MaintenanceWindow.starts_at.desc())
        .limit(6)
    ).all()
    # canaries: a few running servers' SSH ports for the edge to knock on over the tunnel, so
    # the page can say whether hosted servers are reachable. For the agent only — it never
    # publishes them; the public file carries the verdict, not the addresses.
    canaries = []
    for i in db.scalars(
        select(Instance).where(Instance.status == states.RUNNING).order_by(Instance.id).limit(40)
    ).all():
        if i.ip is not None and any(m.protocol == "tcp" and m.target_port == 22 for m in i.edge_mappings):
            canaries.append(f"{i.ip.address}:22")
        if len(canaries) == 3:
            break
    return {"hypervisor": hypervisor_ok(), "maintenance": [_window(w) for w in rows], "canaries": canaries}
