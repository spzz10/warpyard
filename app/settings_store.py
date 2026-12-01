"""Admin-editable platform settings, backed by the `platform_settings` key/value table so a
flip takes effect everywhere (web, API, MCP, worker) without a redeploy.

Reads are cached in-process for 30s: the maintenance banner and the read-only guard consult
these on every request, and a 30s lag on a switch the admin flips a few times a year is
nothing. `set()` refreshes this process's cache immediately; other processes catch up
within the window."""

import json
import logging
import time

from sqlalchemy.orm import Session

from app import database
from app.models import PlatformSetting, utcnow

log = logging.getLogger("warpyard.settings")

CACHE_SECONDS = 30

# every known key with its default — an unknown key reads as None
DEFAULTS: dict[str, object] = {
    # members get their own invite slots (admins always can invite); off = admins only
    "members_can_invite": True,
    # non-empty = amber banner on every logged-in page
    "maintenance_message": "",
    # True = every mutating operation is refused with a 503 (reads keep working)
    "read_only": False,
    # feature flags (FEATURES below): a new capability ships off and an admin turns it on
    "feature_readonly_keys": False,
    "feature_delete_protection": False,
    "feature_notes_tags": False,
    "feature_site_history": False,
    "feature_account_activity": False,
}

# Feature flags: key -> (label, help) for the Platform settings panel. A flag hides the way in
# to a feature (its controls, routes and tools); whatever the feature enforces stays enforced
# when the flag is turned off again.
FEATURES: dict[str, tuple[str, str]] = {
    "feature_readonly_keys": (
        "Read-only API keys",
        "Members can create API keys that can read but not change anything. Off: the choice is hidden; "
        "read-only keys that already exist stay read-only.",
    ),
    "feature_delete_protection": (
        "Delete protection",
        "Members can lock a server so that delete and rebuild are refused (console, API and AI assistants) "
        "until it is unlocked. Off: the switch is hidden; servers that are already locked stay locked and "
        "can still be unlocked.",
    ),
    "feature_notes_tags": (
        "Notes and tags",
        "Members can add notes and up to 8 tags to a server and filter the servers list by tag. Off: both are "
        "hidden; what was saved is kept.",
    ),
    "feature_site_history": (
        "Static-site history",
        "Publishing a static site keeps its last 3 earlier versions, and any of them can be made current again. "
        "Off: nothing is kept on publish and the history is hidden.",
    ),
    "feature_account_activity": (
        "Account activity log",
        "Each member gets an Activity tab on their Account page: sign-ins with time and address, failed sign-ins, "
        "password and key changes, servers created and deleted. Off: the tab is hidden and sign-ins are not recorded.",
    ),
}


def feature(name: str, db: Session | None = None) -> bool:
    """Is the feature flag `feature_<name>` on?"""
    return bool(get(f"feature_{name}", db=db))


_cache: dict[str, tuple[float, object]] = {}


def get(key: str, default: object = None, db: Session | None = None) -> object:
    """Current value of `key` (cached), falling back to `default`, then to DEFAULTS. A DB
    hiccup (or a not-yet-migrated table) degrades to the default rather than taking a page
    down with it. Pass the request's `db` when you have one to reuse its connection."""
    if default is None:
        default = DEFAULTS.get(key)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    try:
        if db is not None:
            row = db.get(PlatformSetting, key)
        else:
            with database.SessionLocal() as own:
                row = own.get(PlatformSetting, key)
    except Exception as e:  # noqa: BLE001 — a settings read must never break a request
        log.warning("settings_store: read of %r failed, using default (%s)", key, e)
        return default
    value = default if row is None else json.loads(row.value)
    _cache[key] = (now + CACHE_SECONDS, value)
    return value


def set(db: Session, key: str, value: object) -> None:  # noqa: A001 — mirrors get()
    """Persist `key` (committed on the caller's session) and refresh this process's cache."""
    row = db.get(PlatformSetting, key)
    if row is None:
        db.add(PlatformSetting(key=key, value=json.dumps(value)))
    else:
        row.value = json.dumps(value)
        row.updated_at = utcnow()
    db.commit()
    _cache[key] = (time.monotonic() + CACHE_SECONDS, value)


def all_settings(db: Session | None = None) -> dict[str, object]:
    return {k: get(k, db=db) for k in DEFAULTS}


def reset() -> None:
    """Drop the cache (tests)."""
    _cache.clear()
