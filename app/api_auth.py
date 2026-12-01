"""API-key auth for the public REST API. Keys look like `wy_<secret>`; only their sha256
is stored. `api_user` is a FastAPI dependency that resolves the Bearer key to a User."""

import hashlib
import secrets

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ApiKey, User, touch_last_login, utcnow

KEY_PREFIX = "wy_"
SCOPES = ("full", "read")
# what a read-only key may send: anything else is a change and is refused, whatever the route
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def generate_key() -> tuple[str, str, str]:
    """Return (full_key, prefix, hash). full_key is shown to the user once."""
    secret = secrets.token_urlsafe(32)
    full = f"{KEY_PREFIX}{secret}"
    return full, full[:12], hashlib.sha256(full.encode()).hexdigest()


def _hash(full_key: str) -> str:
    return hashlib.sha256(full_key.encode()).hexdigest()


def api_user(request: Request, authorization: str = Header(None), db: Session = Depends(get_db)) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing bearer token. Use: Authorization: Bearer wy_...")
    token = authorization.removeprefix("Bearer ").strip()
    row = db.scalar(select(ApiKey).where(ApiKey.key_hash == _hash(token)))
    if row is None or row.user.status != "active":
        raise HTTPException(401, "Invalid or revoked API key.")
    # A read-only key is refused by HTTP method here, in the one place every key passes through,
    # so a route added later is covered without being listed. Anything but "full" is read-only:
    # an unknown scope fails closed.
    if row.scope != "full" and request.method not in READ_METHODS:
        raise HTTPException(403, "This API key is read-only. Use a full-access key to make changes.")
    request.state.api_key_scope = "full" if row.scope == "full" else "read"
    row.last_used_at = utcnow()
    touch_last_login(row.user)
    db.commit()
    return row.user


def admin_api_user(user: User = Depends(api_user)) -> User:
    """The admin surface of the REST API: a valid key whose owner is an admin."""
    if not user.is_admin:
        raise HTTPException(403, "Admin API key required.")
    return user
