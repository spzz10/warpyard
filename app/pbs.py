"""Minimal PBS API client — used only to forget a destroyed server's backup group so a
reused datastore never leaks one tenant's restore points to the next. Group deletion needs
Datastore.Prune (owner+Datastore.Backup is NOT enough — discovered live 2026-07-16, the
forgets had been silently no-oping): the token holds DatastorePowerUser on this datastore
only. Best-effort: backups are prunable garbage after the guest is gone, not state we
depend on."""

import httpx

from app.config import get_settings


def forget_group(vmid: int, backup_type: str = "vm") -> bool:
    """Delete the whole <backup_type>/<vmid> backup group (vm for QEMU, ct for LXC).
    Returns False (never raises) when PBS is unreachable, the token is unset, or the
    group doesn't exist."""
    s = get_settings()
    if not s.PBS_TOKEN:
        return False
    try:
        resp = httpx.delete(
            f"{s.PBS_API_URL}/api2/json/admin/datastore/{s.PBS_DATASTORE}/groups",
            params={"backup-type": backup_type, "backup-id": str(vmid)},
            headers={"Authorization": f"PBSAPIToken={s.PBS_TOKEN}"},
            verify=s.PBS_VERIFY_TLS,
            timeout=30.0,
        )
        return resp.status_code < 400
    except httpx.HTTPError:
        return False
