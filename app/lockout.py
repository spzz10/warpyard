"""Per-account sign-in lockout.

Complements the per-IP throttle in app/ratelimit.py (which a distributed guesser sidesteps):
LOCKOUT_THRESHOLD wrong passwords or second-factor codes against ONE account within
LOCKOUT_WINDOW_MIN minutes lock that account for LOCKOUT_MINUTES, whatever the password.
The owner is emailed once per lock; a successful sign-in, a password reset or an admin
"Unlock now" clears it. Counters live on the User row so they survive restarts and are
shared by every worker process."""

import math
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app import mailer
from app.config import get_settings
from app.models import Event, User, utcnow


def _aware(dt: datetime | None) -> datetime | None:
    # sqlite round-trips naive datetimes
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


def locked_minutes(user: User, now: datetime | None = None) -> int:
    """Whole minutes left on the account's lock (0 = not locked). Rounded up so the message
    never says "0 minutes" while the lock still holds."""
    until = _aware(user.locked_until)
    if until is None:
        return 0
    left = (until - (now or utcnow())).total_seconds()
    return math.ceil(left / 60) if left > 0 else 0


def locked_message(minutes: int) -> str:
    return f"Too many attempts. Try again in {minutes} minute{'' if minutes == 1 else 's'}."


def record_failure(db: Session, user: User) -> int:
    """Count one failed attempt (wrong password or wrong second factor) against the account.
    Returns the lock length in minutes when THIS failure locked the account, else 0. The
    caller commits."""
    s = get_settings()
    now = utcnow()
    last = _aware(user.last_failed_login_at)
    if last is None or now - last > timedelta(minutes=s.LOCKOUT_WINDOW_MIN):
        user.failed_logins = 0  # the previous burst is outside the window — start over
    user.failed_logins = (user.failed_logins or 0) + 1
    user.last_failed_login_at = now
    if user.failed_logins < s.LOCKOUT_THRESHOLD:
        return 0
    user.failed_logins = 0
    user.locked_until = now + timedelta(minutes=s.LOCKOUT_MINUTES)
    db.add(
        Event(
            user_id=user.id,
            action="auth.lockout",
            status="flagged",
            detail={"minutes": s.LOCKOUT_MINUTES, "threshold": s.LOCKOUT_THRESHOLD},
        )
    )
    mailer.send_lockout_notice(user.email, s.LOCKOUT_MINUTES)  # once per lock, by construction
    return s.LOCKOUT_MINUTES


def clear(user: User) -> None:
    """A successful sign-in or a password reset: forget the failures and any lock."""
    user.failed_logins = 0
    user.locked_until = None
    user.last_failed_login_at = None
