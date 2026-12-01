"""Optional TOTP two-factor for the dashboard session (RFC 6238 via pyotp) plus one-time
recovery codes. Bearer surfaces (API keys, OAuth/MCP tokens) are untouched — the second
factor guards the password login only, and everything that rides on that session (the
dashboard, the console, the OAuth consent page) inherits it.

Recovery codes are shown once and stored as sha256 hex digests (a JSON list on the user
row); using one removes its hash."""

import hashlib
import json
import secrets

import pyotp
import segno

from app.models import User, utcnow

ISSUER = "Warpyard"
RECOVERY_COUNT = 10
LOW_RECOVERY = 2  # at or under this many left, the account page nudges a regenerate
VALID_WINDOW = 1  # accept the neighbouring 30-second steps (clock skew)


def new_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def qr_svg(uri: str) -> str:
    """The provisioning URI as an inline <svg> (no image endpoint, no pillow). Dark modules
    on a white background: scanners are unreliable on inverted codes, so the box stays
    light even on the dark page."""
    return segno.make(uri, error="m").svg_inline(scale=4, dark="#000", light="#fff", border=2)


def normalize_code(raw: str) -> str:
    return "".join(ch for ch in (raw or "").strip().lower() if ch.isalnum())


def verify_totp(secret: str | None, code: str) -> bool:
    code = normalize_code(code)
    if not secret or len(code) != 6 or not code.isdigit():
        return False
    return pyotp.TOTP(secret).verify(code, valid_window=VALID_WINDOW)


def is_enabled(user: User) -> bool:
    return bool(user.totp_secret and user.totp_enabled_at)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def new_recovery_codes() -> tuple[list[str], list[str]]:
    """(plaintext codes to show once, their hashes to store). Format xxxx-xxxx."""
    plain = []
    for _ in range(RECOVERY_COUNT):
        raw = secrets.token_hex(4)
        plain.append(f"{raw[:4]}-{raw[4:]}")
    return plain, [_hash(normalize_code(c)) for c in plain]


def recovery_codes_left(user: User) -> int:
    return len(json.loads(user.recovery_codes)) if user.recovery_codes else 0


def use_recovery_code(user: User, code: str) -> bool:
    """Consume `code` if it is one of the account's unused recovery codes."""
    code = normalize_code(code)
    if len(code) != 8 or not user.recovery_codes:
        return False
    digest = _hash(code)
    hashes = json.loads(user.recovery_codes)
    match = next((h for h in hashes if secrets.compare_digest(h, digest)), None)
    if match is None:
        return False
    hashes.remove(match)
    user.recovery_codes = json.dumps(hashes)
    return True


def verify_any(user: User, code: str) -> str | None:
    """Accept a current TOTP code or an unused recovery code (which is consumed). Returns
    "totp", "recovery" or None."""
    if verify_totp(user.totp_secret, code):
        return "totp"
    if use_recovery_code(user, code):
        return "recovery"
    return None


def enable(user: User, secret: str) -> list[str]:
    """Turn 2FA on with `secret` (already verified against a code) and mint fresh recovery
    codes. Returns the plaintext codes — the only time they exist."""
    plain, hashes = new_recovery_codes()
    user.totp_secret = secret
    user.totp_enabled_at = utcnow()
    user.recovery_codes = json.dumps(hashes)
    return plain


def regenerate_recovery(user: User) -> list[str]:
    plain, hashes = new_recovery_codes()
    user.recovery_codes = json.dumps(hashes)
    return plain


def disable(user: User) -> None:
    user.totp_secret = None
    user.totp_enabled_at = None
    user.recovery_codes = None
