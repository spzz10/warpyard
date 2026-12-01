"""Per-account lockout (app/lockout.py) and optional TOTP two-factor (app/twofactor.py):
the login flow, the account Security tab, the admin recovery buttons and the email hooks."""

import html
import json
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from sqlalchemy import select

from app import lockout, mailer, ratelimit, security, twofactor
from app.config import get_settings
from app.models import Event, User

PW = "pw12345678"


def _t(r) -> str:
    return html.unescape(r.text)  # Jinja escapes apostrophes in copy


@pytest.fixture(autouse=True)
def _mail(monkeypatch):
    """Capture the two account notices (patched on the shared mailer module)."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(mailer, "send_lockout_notice", lambda to, minutes: sent.append(("lock", to)) or True)
    monkeypatch.setattr(mailer, "send_2fa_reset_notice", lambda to: sent.append(("2fa_reset", to)) or True)
    return sent


@pytest.fixture()
def member(db, seeded):
    u = seeded["user"]
    u.password_hash = security.hash_password(PW)
    db.commit()
    return u


@pytest.fixture()
def admin(db):
    u = User(email="admin@warpyard.test", password_hash=security.hash_password(PW), is_admin=True)
    db.add(u)
    db.commit()
    return u


def _login(client, email, password=PW, **extra):
    return client.post("/login", data={"email": email, "password": password, **extra}, follow_redirects=False)


def _enable_2fa(client, db, user):
    """Walk the real enrolment: setup → QR page → confirm with a live code. Returns the
    (secret, recovery codes) the page showed once."""
    r = client.post("/account/2fa/setup", follow_redirects=False)
    assert r.status_code == 303
    secret = client.session_data()["totp_setup_secret"]
    page = client.get("/account").text
    assert "<svg" in page and secret in page and "otpauth://" not in page  # QR inline; URI only inside the SVG
    r = client.post("/account/2fa/enable", data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200, r.text
    db.refresh(user)
    assert twofactor.is_enabled(user) and user.totp_secret == secret
    assert "totp_setup_secret" not in client.session_data()
    codes = [line for line in _t(r).split('data-copy="') if len(line) > 9 and line[4] == "-" and line[9] == '"']
    codes = [c[:9] for c in codes]
    assert len(codes) == 10 and all(len(c) == 9 for c in codes)
    return secret, codes


# ── lockout ────────────────────────────────────────────────────────────────────
def test_wrong_passwords_lock_the_account_and_email_once(client, db, member, _mail):
    n = get_settings().LOCKOUT_THRESHOLD
    for _ in range(n - 1):
        r = _login(client, member.email, "nope")
        assert r.status_code == 401 and "don't match" in _t(r)
    db.refresh(member)
    assert member.failed_logins == n - 1 and member.locked_until is None
    r = _login(client, member.email, "nope")
    assert r.status_code == 429 and "Too many attempts. Try again in 15 minutes." in _t(r)
    db.refresh(member)
    assert member.locked_until is not None and member.failed_logins == 0
    # while locked, the RIGHT password is refused too, and no second email goes out
    r = _login(client, member.email)
    assert r.status_code == 429 and "Too many attempts" in _t(r) and "uid" not in client.session_data()
    assert _mail == [("lock", member.email)]
    assert db.scalar(select(Event).where(Event.action == "auth.lockout", Event.user_id == member.id))


def test_lock_expires_and_success_resets_counters(client, db, member):
    member.failed_logins = 3
    member.last_failed_login_at = datetime.now(UTC)
    member.locked_until = datetime.now(UTC) - timedelta(seconds=1)  # just expired
    db.commit()
    assert lockout.locked_minutes(member) == 0
    r = _login(client, member.email)
    assert r.status_code == 303 and r.headers["location"] == "/"
    db.refresh(member)
    assert member.failed_logins == 0 and member.locked_until is None and member.last_failed_login_at is None


def test_failures_outside_the_window_dont_accumulate(db, member):
    member.failed_logins = 4
    member.last_failed_login_at = datetime.now(UTC) - timedelta(minutes=get_settings().LOCKOUT_WINDOW_MIN + 1)
    db.commit()
    assert lockout.record_failure(db, member) == 0  # a fresh burst starts at 1, not 5
    assert member.failed_logins == 1 and member.locked_until is None


def test_unknown_and_suspended_accounts_dont_lock(client, db, member):
    member.status = "suspended"
    db.commit()
    for _ in range(get_settings().LOCKOUT_THRESHOLD + 1):
        assert _login(client, member.email).status_code == 401
        assert _login(client, "ghost@warpyard.test", "x").status_code == 401
    db.refresh(member)
    assert member.locked_until is None and member.failed_logins == 0


def test_per_ip_throttle_still_applies(client, db, member):
    for _ in range(ratelimit.LIMITS["login"]):
        client.post("/login", data={"email": "nobody@warpyard.test", "password": "x"})
    assert _login(client, member.email).status_code == 429
    db.refresh(member)
    assert member.failed_logins == 0  # the IP throttle answers before the account is touched


def test_admin_unlock_and_reset_password_clear_the_lock(client, db, member, admin, monkeypatch):
    member.locked_until = datetime.now(UTC) + timedelta(minutes=10)
    member.failed_logins = 2
    db.commit()
    _login(client, admin.email)
    page = client.get(f"/people/{member.id}").text
    assert "Locked" in page and "Unlock now" in page and f"/people/{member.id}/unlock" in page
    r = client.post(f"/people/{member.id}/unlock", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("?ok=unlocked")
    db.refresh(member)
    assert member.locked_until is None and member.failed_logins == 0
    ev = db.scalar(select(Event).where(Event.action == "admin.user.unlock"))
    assert ev and ev.user_id == admin.id and ev.detail["target_user_id"] == member.id and ev.detail["was_locked"]
    assert "Not locked" in client.get(f"/people/{member.id}").text

    # password reset also clears it
    member.locked_until = datetime.now(UTC) + timedelta(minutes=10)
    db.commit()
    from app.web import _reset_token

    anon = client.__class__(client.app, base_url="https://testserver")
    r = anon.post(f"/reset/{_reset_token(member)}", data={"password": "brandnew123"}, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(member)
    assert member.locked_until is None
    assert _login(anon, member.email, "brandnew123").status_code == 303


def test_member_cannot_unlock(client, db, member):
    _login(client, member.email)
    assert client.post(f"/people/{member.id}/unlock").status_code == 404
    assert client.post(f"/people/{member.id}/reset-2fa").status_code == 404


# ── two-factor: enrolment ───────────────────────────────────────────────────────
def test_enable_flow_shows_qr_then_codes_once(client, db, member):
    _login(client, member.email)
    page = client.get("/account").text
    assert 'data-tab="security"' in page and "/account/2fa/setup" in page
    secret, codes = _enable_2fa(client, db, member)
    assert json.loads(member.recovery_codes) and len(json.loads(member.recovery_codes)) == 10
    assert all(c not in member.recovery_codes for c in codes)  # hashed, never plaintext
    assert db.scalar(select(Event).where(Event.action == "auth.2fa.enable", Event.user_id == member.id))
    # a later render shows the state, not the codes
    page = client.get("/account").text
    assert "10 unused" in page and "Regenerate recovery codes" in page and "Turn off" in page
    assert all(c not in page for c in codes)


def test_enable_rejects_a_wrong_code_and_keeps_the_pending_secret(client, db, member):
    _login(client, member.email)
    client.post("/account/2fa/setup")
    secret = client.session_data()["totp_setup_secret"]
    r = client.post("/account/2fa/enable", data={"code": "000000"})
    assert r.status_code == 422 and "isn't right" in _t(r)
    db.refresh(member)
    assert not twofactor.is_enabled(member) and client.session_data()["totp_setup_secret"] == secret
    # cancel drops it
    client.post("/account/2fa/setup", data={"cancel": "1"})
    assert "totp_setup_secret" not in client.session_data()
    assert client.post("/account/2fa/enable", data={"code": "000000"}).status_code == 422


# ── two-factor: login ───────────────────────────────────────────────────────────
def test_login_requires_the_code_and_completes_like_a_normal_login(client, db, member):
    _login(client, member.email)
    secret, _ = _enable_2fa(client, db, member)
    member.last_login_at = None
    db.commit()

    fresh = client.__class__(client.app, base_url="https://testserver")
    r = _login(fresh, member.email, next="/account")
    assert r.status_code == 303 and r.headers["location"] == "/login/2fa"
    sess = fresh.session_data()
    assert sess.get("pending_2fa_uid") == member.id and "uid" not in sess
    # nothing session-authed works in the pending state
    assert fresh.get("/", follow_redirects=False).status_code == 303
    assert fresh.get("/account", follow_redirects=False).status_code == 303
    assert fresh.get("/oauth/authorize?client_id=x&redirect_uri=y").status_code == 400  # no session leak either way
    page = fresh.get("/login/2fa")
    assert page.status_code == 200 and 'action="/login/2fa"' in _t(page)

    r = fresh.post("/login/2fa", data={"code": pyotp.TOTP(secret).now()}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account"  # `next` honoured
    sess = fresh.session_data()
    assert sess["uid"] == member.id and sess.get("_csrf") and "pending_2fa_uid" not in sess
    db.refresh(member)
    assert member.last_login_at is not None
    assert fresh.get("/", follow_redirects=False).status_code == 200


def test_2fa_page_without_a_pending_password_goes_back_to_login(client, db, member):
    assert client.get("/login/2fa", follow_redirects=False).headers["location"] == "/login"
    assert client.post("/login/2fa", data={"code": "123456"}, follow_redirects=False).headers["location"] == "/login"


def test_pending_marker_expires(client, db, member, monkeypatch):
    _login(client, member.email)
    _enable_2fa(client, db, member)
    fresh = client.__class__(client.app, base_url="https://testserver")
    _login(fresh, member.email)
    import app.web as web

    monkeypatch.setattr(web, "PENDING_2FA_SECONDS", -1)  # every marker is now stale
    r = fresh.get("/login/2fa", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "pending_2fa_uid" not in fresh.session_data()


def test_wrong_codes_count_toward_lockout(client, db, member, _mail):
    _login(client, member.email)
    _enable_2fa(client, db, member)
    fresh = client.__class__(client.app, base_url="https://testserver")
    _login(fresh, member.email)
    fresh.get("/login/2fa")
    n = get_settings().LOCKOUT_THRESHOLD
    for _ in range(n - 1):
        r = fresh.post("/login/2fa", data={"code": "000000"})
        assert r.status_code == 401 and "isn't right" in _t(r)
    r = fresh.post("/login/2fa", data={"code": "000000"})
    assert r.status_code == 429 and "Too many attempts. Try again in 15 minutes." in _t(r)
    db.refresh(member)
    assert member.locked_until is not None and _mail == [("lock", member.email)]
    # locked: even the right code is refused, and so is the password
    r = fresh.post("/login/2fa", data={"code": pyotp.TOTP(member.totp_secret).now()})
    assert r.status_code == 429 and "uid" not in fresh.session_data()
    assert _login(fresh, member.email).status_code == 429


def test_totp_bucket_throttles_per_user(client, db, member):
    _login(client, member.email)
    _enable_2fa(client, db, member)
    fresh = client.__class__(client.app, base_url="https://testserver")
    _login(fresh, member.email)
    fresh.get("/login/2fa")
    for _ in range(ratelimit.LIMITS["totp"]):
        ratelimit.allow("totp", str(member.id))
    r = fresh.post("/login/2fa", data={"code": pyotp.TOTP(member.totp_secret).now()})
    assert r.status_code == 429 and "wait a few minutes" in _t(r)
    assert ratelimit.allow("totp", str(member.id + 1))  # another account's bucket is untouched


def test_recovery_code_works_once_and_low_count_is_flagged(client, db, member):
    _login(client, member.email)
    _, codes = _enable_2fa(client, db, member)

    def fresh_login():
        c = client.__class__(client.app, base_url="https://testserver")
        _login(c, member.email)
        c.get("/login/2fa")
        return c

    c = fresh_login()
    r = c.post("/login/2fa", data={"code": codes[0].upper()}, follow_redirects=False)  # case/dash tolerant
    assert r.status_code == 303 and r.headers["location"] == "/" and c.session_data()["uid"] == member.id
    db.refresh(member)
    assert twofactor.recovery_codes_left(member) == 9
    # the same code again is refused (consumed) and counts as a failure
    c = fresh_login()
    r = c.post("/login/2fa", data={"code": codes[0]})
    assert r.status_code == 401
    db.refresh(member)
    assert member.failed_logins == 1
    # burn down to 2 left: the login lands on the Security tab with the nudge
    for code in codes[1:8]:
        c = fresh_login()
        assert c.post("/login/2fa", data={"code": code}, follow_redirects=False).status_code == 303
    db.refresh(member)
    assert twofactor.recovery_codes_left(member) == 2
    c = fresh_login()
    r = c.post("/login/2fa", data={"code": codes[8]}, follow_redirects=False)
    assert r.headers["location"] == "/account?lowcodes=1#security"
    page = c.get("/account?lowcodes=1").text
    assert "have 1 left" in page and "Running low" in page


def test_regenerate_and_disable(client, db, member):
    _login(client, member.email)
    secret, codes = _enable_2fa(client, db, member)
    # regenerate needs the current code
    r = client.post("/account/2fa/recovery", data={"code": codes[0]})
    assert r.status_code == 422 and "current code" in _t(r)
    r = client.post("/account/2fa/recovery", data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200 and "New recovery codes generated" in _t(r)
    db.refresh(member)
    assert not twofactor.use_recovery_code(member, codes[1])  # the old set is void
    assert twofactor.recovery_codes_left(member) == 10
    # disable needs a current code or a recovery code
    r = client.post("/account/2fa/disable", data={"code": "999999"})
    assert r.status_code == 422
    db.refresh(member)
    assert twofactor.is_enabled(member)
    r = client.post("/account/2fa/disable", data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200 and "is off" in _t(r)
    db.refresh(member)
    assert member.totp_secret is None and member.totp_enabled_at is None and member.recovery_codes is None
    assert db.scalar(select(Event).where(Event.action == "auth.2fa.disable", Event.user_id == member.id))
    # password alone signs in again
    fresh = client.__class__(client.app, base_url="https://testserver")
    assert _login(fresh, member.email).headers["location"] == "/"


def test_disable_with_a_recovery_code(client, db, member):
    _login(client, member.email)
    _, codes = _enable_2fa(client, db, member)
    assert client.post("/account/2fa/disable", data={"code": codes[3]}).status_code == 200
    db.refresh(member)
    assert not twofactor.is_enabled(member)


def test_admin_reset_2fa_emails_the_owner(client, db, member, admin, _mail):
    _login(client, member.email)
    _enable_2fa(client, db, member)
    adm = client.__class__(client.app, base_url="https://testserver")
    _login(adm, admin.email)
    page = adm.get(f"/people/{member.id}").text
    assert "Reset 2FA" in page and f"/people/{member.id}/reset-2fa" in page
    r = adm.post(f"/people/{member.id}/reset-2fa", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("?ok=2fa_reset")
    db.refresh(member)
    assert not twofactor.is_enabled(member) and member.recovery_codes is None
    assert ("2fa_reset", member.email) in _mail
    ev = db.scalar(select(Event).where(Event.action == "admin.user.reset_2fa"))
    assert ev and ev.user_id == admin.id and ev.detail["target_user_id"] == member.id
    assert "Reset 2FA" not in adm.get(f"/people/{member.id}").text  # nothing to reset now
    r = adm.post(f"/people/{member.id}/reset-2fa", follow_redirects=False)
    assert "isn%27t%20on" in r.headers["location"] or "isn't on" in r.headers["location"]
    # the admin API mirrors the state
    body = adm.get(f"/people/{member.id}").text
    assert "Off" in body


def test_password_reset_does_not_bypass_2fa(client, db, member):
    _login(client, member.email)
    _enable_2fa(client, db, member)
    from app.web import _reset_token

    anon = client.__class__(client.app, base_url="https://testserver")
    r = anon.post(f"/reset/{_reset_token(member)}", data={"password": "brandnew123"}, follow_redirects=False)
    assert r.status_code == 303 and "uid" not in anon.session_data()
    r = _login(anon, member.email, "brandnew123")
    assert r.status_code == 303 and r.headers["location"] == "/login/2fa"
    assert "uid" not in anon.session_data()
    db.refresh(member)
    assert twofactor.is_enabled(member)


def test_bearer_surfaces_ignore_2fa(client, db, member):
    from app.api_auth import generate_key
    from app.models import ApiKey

    _login(client, member.email)
    _enable_2fa(client, db, member)
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=member.id, name="k", prefix=prefix, key_hash=key_hash))
    db.commit()
    anon = client.__class__(client.app, base_url="https://testserver")
    r = anon.get("/api/v1/servers", headers={"Authorization": f"Bearer {full}"})
    assert r.status_code == 200


def test_helpers(db, member):
    plain, hashes = twofactor.new_recovery_codes()
    assert len(plain) == 10 and all(len(c) == 9 and c[4] == "-" for c in plain) and len(set(hashes)) == 10
    assert twofactor.normalize_code(" AB12-cd34 ") == "ab12cd34"
    assert not twofactor.verify_totp(None, "123456") and not twofactor.verify_totp("ABCDEFGH", "12345")
    assert lockout.locked_message(1) == "Too many attempts. Try again in 1 minute."
    member.locked_until = datetime.now(UTC) + timedelta(seconds=61)
    assert lockout.locked_minutes(member) == 2  # rounded up, never "0 minutes" while locked
    uri = twofactor.provisioning_uri("ABCDEFGH", "a@b.test")
    assert uri.startswith("otpauth://totp/Warpyard:a%40b.test?secret=ABCDEFGH&issuer=Warpyard")
    assert twofactor.qr_svg(uri).startswith("<svg")
