"""Warpyard dashboard — server-rendered (Jinja + HTMX). Session auth via a signed
cookie. Reuses the same domain logic as the JSON API; power actions post back HTMX
fragments so the server cards update in place."""

import hmac
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import (
    aihub,
    autosleep,
    capacity,
    csrf,
    favicon_gen,
    guest,
    hoststats,
    lockout,
    mailer,
    maintenance,
    poppaping,
    ratelimit,
    security,
    service,
    settings_store,
    states,
    twofactor,
    usage,
)
from app.config import get_settings, session_secret
from app.database import get_db
from app.jobs import queue
from app.models import (
    EdgeMapping,
    Event,
    Image,
    Instance,
    Invite,
    InviteRequest,
    Plan,
    SshKey,
    UsageSample,
    User,
    touch_last_login,
    utcnow,
)
from app.proxmox import ProxmoxError
from app.templating import make_templates

router = APIRouter(tags=["web"])
templates = make_templates()

# status → (label, tone) for the status indicator
STATUS_TONE = {
    states.RUNNING: ("Running", "go"),
    states.PROVISIONING: ("Creating", "work"),
    states.BOOTING: ("Booting", "work"),
    states.STARTING: ("Starting", "work"),
    states.STOPPING: ("Stopping", "work"),
    states.REBOOTING: ("Rebooting", "work"),
    states.REBUILDING: ("Rebuilding", "work"),
    states.RESIZING: ("Resizing", "work"),
    states.RESTORING: ("Restoring", "work"),
    states.STOPPED: ("Stopped", "idle"),
    states.SLEEPING: ("Sleeping", "sleep"),
    states.SUSPENDED: ("Suspended", "warn"),
    states.DESTROYING: ("Deleting", "warn"),
    states.ERROR: ("Error", "bad"),
}


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    # a suspended account's session cookie is void everywhere, not just at the login form —
    # this is what "revokes" an active browser session the moment an admin suspends someone
    return user if user is not None and user.status == "active" else None


def _require(request: Request, db: Session):
    user = current_user(request, db)
    return user


def _safe_next(nxt: str | None) -> str:
    # only allow same-origin relative paths (prevents open-redirect)
    return nxt if (nxt and nxt.startswith("/") and not nxt.startswith("//")) else "/"


def _login_redirect(request: Request) -> RedirectResponse:
    """Send a logged-out user to /login, remembering where they were headed (GET pages only —
    a POST path isn't revisitable after login)."""
    path = request.url.path
    if request.method == "GET" and path not in ("/", "/login", "/logout"):
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/login?next={quote(path + q)}", status_code=303)
    return RedirectResponse("/login", status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = ""):
    return templates.TemplateResponse(request, "login.html", {"error": None, "next": _safe_next(next)})


@router.post("/login")
def login(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
):
    if not ratelimit.allow("login", ratelimit.client_key(request)):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Too many attempts — wait a few minutes and try again.", "next": _safe_next(next)},
            status_code=429,
        )
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    # a locked account answers the same way whatever the password — no oracle while locked
    if user is not None and (left := lockout.locked_minutes(user)):
        return _login_page(request, lockout.locked_message(left), next, 429)
    ok, upgraded = security.verify_password(password, user.password_hash if user else None)
    if not ok or user.status != "active":
        if user is not None and user.status == "active":
            service.note_account_event(db, user, "auth.login_failed", ip=ratelimit.client_key(request), status="failed")
            if minutes := lockout.record_failure(db, user):
                db.commit()
                return _login_page(request, lockout.locked_message(minutes), next, 429)
            db.commit()
        return _login_page(request, "That email and password don't match an account.", next, 401)
    if upgraded:  # transparently persist a re-hash (bcrypt cost bump)
        user.password_hash = upgraded
    lockout.clear(user)
    if twofactor.is_enabled(user):
        # password checked, second factor pending: NO uid yet — nothing session-authed works
        # until /login/2fa completes. A short-lived marker is all the browser holds.
        # Recorded so that a correct password with an abandoned second step still leaves a trace.
        service.note_account_event(db, user, "auth.2fa.challenge", ip=ratelimit.client_key(request))
        db.commit()
        request.session.pop("uid", None)
        request.session["pending_2fa_uid"] = user.id
        request.session["pending_2fa_at"] = time.time()
        request.session["pending_2fa_next"] = _safe_next(next)
        return RedirectResponse("/login/2fa", status_code=303)
    return _complete_login(request, db, user, next)


def _login_page(request: Request, error: str, next: str, status: int) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "login.html", {"error": error, "next": _safe_next(next)}, status_code=status
    )


def _complete_login(request: Request, db: Session, user: User, next: str) -> RedirectResponse:
    """The one place a dashboard session is born — the password-only path and the second
    factor both land here, so the session fields, the CSRF mint and last_login_at can't drift."""
    touch_last_login(user)
    service.note_account_event(db, user, "auth.login", ip=ratelimit.client_key(request))
    db.commit()
    for k in ("pending_2fa_uid", "pending_2fa_at", "pending_2fa_next"):
        request.session.pop(k, None)
    request.session["uid"] = user.id
    csrf.get_token(request.session)  # mint now so the first HTMX action after login has one
    return RedirectResponse(_safe_next(next), status_code=303)


# ── second factor ──────────────────────────────────────────────────────────────
PENDING_2FA_SECONDS = 300  # the password check is good for this long while the code is typed


def _pending_2fa_user(request: Request, db: Session) -> User | None:
    """The account whose password just checked out, if the marker is fresh. A stale or
    missing marker is dropped so the browser starts over at the password."""
    uid = request.session.get("pending_2fa_uid")
    at = request.session.get("pending_2fa_at") or 0
    user = db.get(User, uid) if uid else None
    if user is None or user.status != "active" or time.time() - at > PENDING_2FA_SECONDS:
        for k in ("pending_2fa_uid", "pending_2fa_at", "pending_2fa_next"):
            request.session.pop(k, None)
        return None
    if not twofactor.is_enabled(user):
        return None  # 2FA was reset between the password and the code — plain login again
    return user


def _2fa_page(request: Request, user: User, error: str | None = None, status: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "login_2fa.html",
        {"error": error, "codes_left": twofactor.recovery_codes_left(user)},
        status_code=status,
    )


@router.get("/login/2fa", response_class=HTMLResponse)
def login_2fa_form(request: Request, db: Session = Depends(get_db)):
    user = _pending_2fa_user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return _2fa_page(request, user)


@router.post("/login/2fa")
def login_2fa(request: Request, db: Session = Depends(get_db), code: str = Form("")):
    user = _pending_2fa_user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not ratelimit.allow("totp", str(user.id)):
        return _2fa_page(request, user, "Too many attempts — wait a few minutes and try again.", 429)
    if left := lockout.locked_minutes(user):
        return _2fa_page(request, user, lockout.locked_message(left), 429)
    how = twofactor.verify_any(user, code)
    if how is None:
        service.note_account_event(
            db, user, "auth.login_failed", ip=ratelimit.client_key(request), status="failed", via="2fa"
        )
        if minutes := lockout.record_failure(db, user):
            db.commit()
            return _2fa_page(request, user, lockout.locked_message(minutes), 429)
        db.commit()
        return _2fa_page(request, user, "That code isn't right.", 401)
    lockout.clear(user)
    nxt = request.session.get("pending_2fa_next") or "/"
    if how == "recovery" and twofactor.recovery_codes_left(user) <= twofactor.LOW_RECOVERY:
        nxt = "/account?lowcodes=1#security"  # running out — land on the page that fixes it
    return _complete_login(request, db, user, nxt)


@router.get("/join/{token}", response_class=HTMLResponse)
def join_form(request: Request, token: str, db: Session = Depends(get_db)):
    invite = db.scalar(select(Invite).where(Invite.token == token, Invite.redeemed_by.is_(None)))
    if not invite:
        return templates.TemplateResponse(request, "join.html", {"invite": None, "token": token, "error": None})
    return templates.TemplateResponse(request, "join.html", {"invite": invite, "token": token, "error": None})


@router.post("/join/{token}")
def join_submit(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
    email: str = Form(...),
    password: str = Form(...),
    accept: str = Form(""),
):
    invite = db.scalar(select(Invite).where(Invite.token == token, Invite.redeemed_by.is_(None)))
    email = email.strip().lower()
    err = None
    if not invite:
        err = "This invite has already been used or doesn't exist."
    elif not accept:
        # the expectations click-through is server-side validated — the checkbox's `required` is a convenience
        err = "Tick the box to confirm you've read the expectations."
    elif invite.email and invite.email.strip().lower() != email:
        err = "This invite is pinned to a different email address."
    elif len(password) < 8:
        err = "Use a passphrase of at least 8 characters."
    elif db.scalar(select(User).where(User.email == email)):
        err = "There's already an account with that email."
    if err:
        return templates.TemplateResponse(
            request,
            "join.html",
            {"invite": invite, "token": token, "error": err, "email": email, "accepted": bool(accept)},
            status_code=422,
        )
    user = User(email=email, password_hash=security.hash_password(password))
    db.add(user)
    db.flush()
    invite.redeemed_by = user.id
    invite.redeemed_at = utcnow()
    db.commit()
    request.session["uid"] = user.id
    csrf.get_token(request.session)
    # brand-new account: the setup guide (SSH key or console → first server → what next)
    return RedirectResponse("/welcome", status_code=303)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return _login_redirect(request)


@router.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    # browsers/tools that ignore the <link rel=icon> still probe this path
    return RedirectResponse("/static/favicon.svg", status_code=308)


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@router.get("/request-invite", response_class=HTMLResponse)
def request_invite_form(request: Request, sent: str = ""):
    """Public: the marketing site's 'Request an invite' lands here (nobody uses mailto)."""
    return templates.TemplateResponse(request, "request_invite.html", {"sent": bool(sent), "error": None})


@router.post("/request-invite")
def request_invite_submit(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(""),
    message: str = Form(""),
    website: str = Form(""),  # honeypot — humans never see or fill it
):
    if website.strip():
        return RedirectResponse("/request-invite?sent=1", status_code=303)  # bot: pretend success
    email = email.strip().lower()[:255]
    if not _EMAIL_RE.fullmatch(email):
        return templates.TemplateResponse(
            request,
            "request_invite.html",
            {"sent": False, "error": "That doesn't look like an email address."},
            status_code=422,
        )
    # one pending request per address — repeat submits are a quiet no-op
    existing = db.scalar(select(InviteRequest).where(InviteRequest.email == email, InviteRequest.status == "pending"))
    if not existing:
        db.add(InviteRequest(email=email, message=message.strip()[:300] or None))
        db.commit()
        admins = db.scalars(select(User).where(User.is_admin.is_(True))).all()
        for admin in admins:
            if not admin.email.endswith("@" + get_settings().BASE_DOMAIN):  # system inboxes nobody reads
                mailer.send_invite_request_notice(admin.email, email, message.strip()[:300] or None)
    return RedirectResponse("/request-invite?sent=1", status_code=303)


@router.post("/invites/requests/{req_id}/approve")
def invite_request_approve(request: Request, req_id: int, db: Session = Depends(get_db)):
    user, denied = _admin_or_404(request, db)
    if denied:
        return denied
    req = db.get(InviteRequest, req_id)
    if req and req.status == "pending":
        inv = Invite(token=security.new_invite_token(), email=req.email, note="requested via site", created_by=user.id)
        db.add(inv)
        req.status = "invited"
        db.commit()
        ok = mailer.send_invite(req.email, _invite_url(inv), None)
        return RedirectResponse(f"/invites?flash={'sent' if ok else 'sendfail'}", status_code=303)
    return RedirectResponse("/invites", status_code=303)


@router.post("/invites/requests/{req_id}/dismiss")
def invite_request_dismiss(request: Request, req_id: int, db: Session = Depends(get_db)):
    user, denied = _admin_or_404(request, db)
    if denied:
        return denied
    req = db.get(InviteRequest, req_id)
    if req and req.status == "pending":
        req.status = "dismissed"
        db.commit()
    return RedirectResponse("/invites", status_code=303)


@router.get("/fav/{label}.png", include_in_schema=False)
def default_favicon(label: str):
    """Public: deterministic monogram favicon for a tenant site. The edge rewrites a
    tenant's 404ing /favicon.ico here so every site gets a tab icon by default."""
    label = label.lower()
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", label):
        raise HTTPException(404)
    return Response(
        favicon_gen.monogram_png(label),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ── sites & tunnels ──────────────────────────────────────────────────────────────
@router.get("/sites", response_class=HTMLResponse)
def sites_page(request: Request, db: Session = Depends(get_db), err: str = ""):
    user = current_user(request, db)
    if not user:
        return _login_redirect(request)
    s = get_settings()
    return templates.TemplateResponse(
        request,
        "sites.html",
        {
            "user": user,
            "err": err[:300],
            "tunnels": service.list_tunnels(db, user),
            "sites": service.list_sites(db, user),
            "site_history": service.site_history(db, user),
            "sites_on": s.SITES_ENABLED,
            "max_sites": s.MAX_SITES,
            "site_max_mb": s.SITE_MAX_BYTES // 1_000_000,
            "gateway_on": s.GATEWAY_ENABLED,
            "max_tunnels": s.MAX_TUNNELS,
            "has_keys": bool(user.ssh_keys),
            "base_domain": s.BASE_DOMAIN,
        },
    )


@router.post("/sites")
async def site_publish(
    request: Request, db: Session = Depends(get_db), name: str = Form(""), bundle: UploadFile = File(...)
):
    """Upload a zipped folder as a static site (htmx form: the CSRF token rides in the header,
    refusals come back as a sentence for the toast)."""
    user = current_user(request, db)
    if not user:
        return PlainTextResponse("Sign in again to continue.", status_code=401)
    cap = get_settings().SITE_MAX_BYTES
    raw = await bundle.read(cap + 1)
    try:
        service.publish_site(db, user, name, zip_bytes=raw)
    except service.ServiceError as e:
        return PlainTextResponse(e.message, status_code=e.status if e.status in (409, 422, 429, 503) else 422)
    return Response(status_code=204, headers={"HX-Redirect": "/sites"})


@router.post("/sites/{name}/versions/{version_id}/rollback")
def site_rollback(name: str, version_id: int, request: Request, db: Session = Depends(get_db)):
    user = current_user(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.rollback_site(db, user, name, version_id)
    except service.ServiceError as e:
        return RedirectResponse(f"/sites?err={quote(e.message)}", status_code=303)
    return RedirectResponse("/sites", status_code=303)


@router.post("/sites/{name}/delete")
def site_delete(name: str, request: Request, db: Session = Depends(get_db)):
    user = current_user(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.delete_site(db, user, name)
    except service.ServiceError as e:
        return RedirectResponse(f"/sites?err={quote(e.message)}", status_code=303)
    return RedirectResponse("/sites", status_code=303)


@router.post("/tunnels")
def tunnel_create(request: Request, db: Session = Depends(get_db), name: str = Form("")):
    user = current_user(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.create_tunnel(db, user, name)
    except service.ServiceError as e:
        return RedirectResponse(f"/sites?err={quote(e.message)}", status_code=303)
    return RedirectResponse("/sites", status_code=303)


@router.post("/tunnels/{tunnel_id}/delete")
def tunnel_delete(tunnel_id: int, request: Request, db: Session = Depends(get_db)):
    user = current_user(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.delete_tunnel(db, user, tunnel_id)
    except service.ServiceError as e:
        return RedirectResponse(f"/sites?err={quote(e.message)}", status_code=303)
    return RedirectResponse("/sites", status_code=303)


@router.get("/site-hosts/{label}", include_in_schema=False)
def site_hosts(label: str, db: Session = Depends(get_db)):
    """Public: the active custom domains of one server, one per line. Polled by the server's own
    tenant-TLS script so its Caddy serves (and gets certificates for) them — see service.site_hosts."""
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", label.lower()):
        raise HTTPException(404)
    hosts = service.site_hosts(db, label)
    return PlainTextResponse("".join(f"{h}\n" for h in hosts), headers={"Cache-Control": "no-store"})


_SETUP_SH = Path(__file__).resolve().parent.parent / "deploy" / "addons" / "setup.sh"


@router.get("/setup.sh")
def setup_script():
    # public add-on installer a user runs on their own server: curl … | sudo bash -s docker
    return PlainTextResponse(_SETUP_SH.read_text(), media_type="text/x-shellscript")


# ── password reset (email link) ────────────────────────────────────────────────
RESET_MAX_AGE = 3600  # 1 hour


def _reset_serializer() -> URLSafeTimedSerializer:
    # same secret as the session middleware — never a hardcoded fallback (this repo
    # is public; a constant here would let anyone forge reset tokens)
    return URLSafeTimedSerializer(session_secret(), salt="pw-reset")


def _reset_token(user: User) -> str:
    # embed a slice of the current hash so the link dies the moment the password changes (single-use)
    return _reset_serializer().dumps({"uid": user.id, "fp": user.password_hash[-16:]})


def _reset_user(db: Session, token: str) -> User | None:
    try:
        data = _reset_serializer().loads(token, max_age=RESET_MAX_AGE)
    except BadData:
        return None
    user = db.get(User, data.get("uid"))
    if not user or user.status != "active":
        return None
    if not hmac.compare_digest(user.password_hash[-16:], str(data.get("fp") or "")):
        return None
    return user


@router.get("/reset", response_class=HTMLResponse)
def reset_request(request: Request, sent: str = ""):
    return templates.TemplateResponse(request, "reset_request.html", {"sent": bool(sent)})


@router.post("/reset")
def reset_send(request: Request, db: Session = Depends(get_db), email: str = Form(...)):
    # throttled (it triggers real emails); the redirect stays identical so a throttled
    # caller still learns nothing about which accounts exist
    if not ratelimit.allow("reset", ratelimit.client_key(request)):
        return RedirectResponse("/reset?sent=1", status_code=303)
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user and user.status == "active":
        url = f"{get_settings().PUBLIC_URL.rstrip('/')}/reset/{_reset_token(user)}"
        mailer.send_password_reset(user.email, url)
    # identical response whether or not the email exists (no account enumeration)
    return RedirectResponse("/reset?sent=1", status_code=303)


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_form(request: Request, token: str, db: Session = Depends(get_db)):
    user = _reset_user(db, token)
    return templates.TemplateResponse(
        request, "reset_form.html", {"valid": user is not None, "token": token, "error": None}
    )


@router.post("/reset/{token}")
def reset_apply(request: Request, token: str, db: Session = Depends(get_db), password: str = Form(...)):
    user = _reset_user(db, token)
    if not user:
        return templates.TemplateResponse(request, "reset_form.html", {"valid": False, "token": token, "error": None})
    if len(password) < 8:
        return templates.TemplateResponse(
            request,
            "reset_form.html",
            {"valid": True, "token": token, "error": "Use a passphrase of at least 8 characters."},
            status_code=422,
        )
    user.password_hash = security.hash_password(password)
    lockout.clear(user)  # the owner proved the mailbox — a lockout from guessing is moot
    _revoke_oauth_tokens(db, user)  # a reset is what you do after a compromise
    service.note_account_event(db, user, "auth.password_reset", ip=ratelimit.client_key(request))
    db.commit()
    # no session is minted here: the new password still goes through /login (and 2FA)
    return RedirectResponse("/login?reset=1", status_code=303)


@router.get("/docs", response_class=HTMLResponse)
def api_docs(request: Request, db: Session = Depends(get_db)):
    # invite-only platform — the reference is for signed-in users, not anonymous visitors
    user = _require(request, db)
    if not user:
        return RedirectResponse("/login?next=/docs", status_code=303)
    s = get_settings()
    return templates.TemplateResponse(
        request,
        "api_docs.html",
        {"user": user, "gateway_host": s.gateway_host, "gateway_port": s.GATEWAY_PORT, "base_domain": s.BASE_DOMAIN},
    )


@router.get("/docs/platform", response_class=HTMLResponse)
def platform_docs(request: Request, db: Session = Depends(get_db)):
    # invite-only platform — the handbook is for signed-in users, not anonymous visitors
    user = _require(request, db)
    if not user:
        return RedirectResponse("/login?next=/docs/platform", status_code=303)
    return templates.TemplateResponse(request, "platform_docs.html", {"user": user})


def _revoke_oauth_tokens(db: Session, user: User) -> None:
    from app import oauth  # oauth imports this module

    oauth.revoke_user_tokens(db, user.id)


def _account_ctx(user: User, db: Session, **extra) -> dict:
    from app import oauth
    from app.models import ApiKey, HttpRoute

    keys = db.scalars(select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.id.desc())).all()
    # read-only overview of every custom domain across the user's servers (managed on each
    # server's page — a domain points to a specific server)
    rows = db.execute(
        select(HttpRoute, Instance)
        .join(Instance, HttpRoute.instance_id == Instance.id)
        .where(
            Instance.user_id == user.id,
            HttpRoute.kind == "custom",
            Instance.status.notin_(states.TERMINAL_STATES),
        )
        .order_by(HttpRoute.hostname)
    ).all()
    domains = [{"hostname": r.hostname, "status": r.status, "server": i.label, "server_id": i.id} for r, i in rows]
    my_invites = db.scalars(select(Invite).where(Invite.created_by == user.id).order_by(Invite.id.desc())).all()
    invites_left = None if user.is_admin else max(0, user.max_invites - len(my_invites))
    ctx = {
        "user": user,
        # the Invites tab only exists for members while the platform switch allows it
        "can_invite": _can_invite(user, db),
        "error": None,
        "ok": False,
        "api_keys": keys,
        "connected_apps": oauth.connected_apps(db, user),
        "new_key": None,
        "key_error": None,
        "domains": domains,
        "my_invites": my_invites,
        "invites_left": invites_left,
        "email_on": bool(get_settings().WARPYARD_RESEND_TOKEN),
        "base_url": get_settings().PUBLIC_URL.rstrip("/"),
        "partner_on": bool(get_settings().WARPYARD_POPPAPING_PARTNER_SECRET),
        # no usage fetch here — the account page must render without the GPU host
        "ai_key": service.get_ai_key(db, user),
        # private images saved from the user's servers (building / active / error)
        "images": [service.image_json(im) for im in service.list_private_images(db, user)],
        "image_limit": get_settings().MAX_PRIVATE_IMAGES,
        "img_error": None,
        # Activity tab: the member's own recent events (None hides the tab while the feature is off)
        "activity": (
            {
                "signins": service.account_activity(db, user, 30, kind="signins"),
                "other": service.account_activity(db, user, 100, kind="other"),
            }
            if settings_store.feature("account_activity", db)
            else None
        ),
        # Security tab (two-factor)
        "totp_on": twofactor.is_enabled(user),
        "codes_left": twofactor.recovery_codes_left(user),
        "low_codes": twofactor.LOW_RECOVERY,
        "totp_setup": None,  # {secret, uri, svg} while an enrolment is in progress
        "new_recovery_codes": None,  # shown exactly once, right after enable / regenerate
        "sec_error": None,
        "sec_ok": None,
        "low_codes_flash": False,  # just signed in with a recovery code and few remain
        "open_tab": None,
    }
    ctx.update(extra)
    return ctx


def _totp_setup_ctx(request: Request, user: User) -> dict | None:
    """The in-progress enrolment (secret parked in the session until a code proves the
    authenticator has it), rendered as QR + text secret. None when nothing is pending."""
    secret = request.session.get("totp_setup_secret")
    if not secret or twofactor.is_enabled(user):
        return None
    uri = twofactor.provisioning_uri(secret, user.email)
    return {"secret": secret, "uri": uri, "svg": twofactor.qr_svg(uri)}


def _security_page(request: Request, user: User, db: Session, status: int = 200, **extra) -> HTMLResponse:
    ctx = _account_ctx(user, db, totp_setup=_totp_setup_ctx(request, user), open_tab="security", **extra)
    return templates.TemplateResponse(request, "account.html", ctx, status_code=status)


@router.post("/account/2fa/setup")
def totp_setup(request: Request, db: Session = Depends(get_db), cancel: str = Form("")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if cancel or twofactor.is_enabled(user):
        request.session.pop("totp_setup_secret", None)
    else:
        request.session["totp_setup_secret"] = twofactor.new_secret()
    return RedirectResponse("/account#security", status_code=303)


@router.post("/account/2fa/enable")
def totp_enable(request: Request, db: Session = Depends(get_db), code: str = Form("")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if twofactor.is_enabled(user):
        return RedirectResponse("/account#security", status_code=303)
    secret = request.session.get("totp_setup_secret")
    if not secret:
        return _security_page(request, user, db, 422, sec_error="Start the setup again — the pending secret expired.")
    if not twofactor.verify_totp(secret, code):
        return _security_page(request, user, db, 422, sec_error="That code isn't right. Check the app and try again.")
    codes = twofactor.enable(user, secret)
    request.session.pop("totp_setup_secret", None)
    db.add(Event(user_id=user.id, action="auth.2fa.enable", status="succeeded", detail={}))
    db.commit()
    return _security_page(request, user, db, new_recovery_codes=codes, sec_ok="Two-factor authentication is on.")


@router.post("/account/2fa/recovery")
def totp_regenerate(request: Request, db: Session = Depends(get_db), code: str = Form("")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if not twofactor.is_enabled(user):
        return RedirectResponse("/account#security", status_code=303)
    if not twofactor.verify_totp(user.totp_secret, code):
        return _security_page(request, user, db, 422, sec_error="Enter the current code from your authenticator app.")
    codes = twofactor.regenerate_recovery(user)
    db.add(Event(user_id=user.id, action="auth.2fa.recovery_regen", status="succeeded", detail={}))
    db.commit()
    return _security_page(request, user, db, new_recovery_codes=codes, sec_ok="New recovery codes generated.")


@router.post("/account/2fa/disable")
def totp_disable(request: Request, db: Session = Depends(get_db), code: str = Form("")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if not twofactor.is_enabled(user):
        return RedirectResponse("/account#security", status_code=303)
    if twofactor.verify_any(user, code) is None:
        return _security_page(request, user, db, 422, sec_error="Enter a current code or one of your recovery codes.")
    twofactor.disable(user)
    db.add(Event(user_id=user.id, action="auth.2fa.disable", status="succeeded", detail={}))
    db.commit()
    return RedirectResponse("/account?secok=off#security", status_code=303)


def _can_invite(user: User, db: Session) -> bool:
    return user.is_admin or bool(settings_store.get("members_can_invite", db=db))


@router.post("/account/invites")
def account_invite_mint(request: Request, db: Session = Depends(get_db), email: str = Form(""), note: str = Form("")):
    """Members can invite a couple of friends (while the platform switch allows it); admins
    are unlimited (they also have /invites)."""
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if not _can_invite(user, db):
        return error_page(
            request,
            403,
            "Invites are off",
            "Only admins can send invites right now. Ask an admin to invite them.",
            user,
        )
    if not user.is_admin:
        used = db.scalar(select(func.count()).select_from(Invite).where(Invite.created_by == user.id)) or 0
        if used >= user.max_invites:
            return RedirectResponse("/account?inverr=1#invites", status_code=303)
    inv = Invite(
        token=security.new_invite_token(),
        email=(email.strip().lower() or None),
        note=(note.strip()[:120] or None),
        created_by=user.id,
    )
    db.add(inv)
    db.commit()
    if inv.email:
        mailer.send_invite(inv.email, _invite_url(inv), inv.note)
    return RedirectResponse("/account#invites", status_code=303)


@router.post("/account/ai-key")
def account_ai_key_enable(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.enable_ai_key(db, user)
    except service.ServiceError as e:
        return RedirectResponse(f"/account?aierr={quote(e.message)}#ai", status_code=303)
    return RedirectResponse("/account#ai", status_code=303)


@router.post("/account/ai-key/rotate")
def account_ai_key_rotate(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.rotate_ai_key(db, user)
    except service.ServiceError as e:
        return RedirectResponse(f"/account?aierr={quote(e.message)}#ai", status_code=303)
    return RedirectResponse("/account#ai", status_code=303)


@router.post("/account/ai-key/disable")
def account_ai_key_disable(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.disable_ai_key(db, user)
    except service.ServiceError as e:
        return RedirectResponse(f"/account?aierr={quote(e.message)}#ai", status_code=303)
    return RedirectResponse("/account#ai", status_code=303)


@router.post("/account/poppaping/provision")
def account_poppaping_provision(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    secret = get_settings().WARPYARD_POPPAPING_PARTNER_SECRET
    if secret and not user.poppaping_api_key:
        try:
            key = poppaping.provision_account(secret, user.email)
        except poppaping.PoppaPingError as e:
            return RedirectResponse(f"/account?pperr={quote(e.message)}#monitoring", status_code=303)
        if key is None:
            msg = "A PoppaPing account with your email already exists — create an API key there and paste it here."
            return RedirectResponse(f"/account?pperr={quote(msg)}#monitoring", status_code=303)
        user.poppaping_api_key = key
        db.commit()
    return RedirectResponse("/account#monitoring", status_code=303)


@router.post("/account/poppaping")
def account_poppaping_key(
    request: Request, db: Session = Depends(get_db), api_key: str = Form(""), disconnect: str = Form("")
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if disconnect:
        user.poppaping_api_key = None
    elif api_key.strip():
        user.poppaping_api_key = api_key.strip()[:100]
    db.commit()
    return RedirectResponse("/account#monitoring", status_code=303)


@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    return templates.TemplateResponse(
        request,
        "account.html",
        _account_ctx(
            user,
            db,
            key_error=request.query_params.get("keyerr") or None,
            ai_error=request.query_params.get("aierr") or None,
            img_error=request.query_params.get("imgerr") or None,
            totp_setup=_totp_setup_ctx(request, user),
            low_codes_flash=bool(request.query_params.get("lowcodes")),
            ok=bool(request.query_params.get("pwok")),
            sec_ok="Two-factor authentication is off." if request.query_params.get("secok") == "off" else None,
            saved=SAVED_MESSAGES.get(request.query_params.get("saved", ""), ""),
            open_tab="security" if request.query_params.get("secok") else None,
        ),
    )


@router.post("/account/api-keys", response_class=HTMLResponse)
def api_key_create(request: Request, db: Session = Depends(get_db), name: str = Form(""), scope: str = Form("full")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    from app.api_auth import SCOPES, generate_key
    from app.models import ApiKey

    # A read-only key is only on offer while the feature is on. A request for one is refused
    # otherwise, never quietly turned into a full-access key.
    if scope not in SCOPES or (scope != "full" and not settings_store.feature("readonly_keys", db)):
        return HTMLResponse("Unknown key type.", status_code=422)
    full, prefix, key_hash = generate_key()
    db.add(
        ApiKey(user_id=user.id, name=(name.strip()[:64] or "api key"), prefix=prefix, key_hash=key_hash, scope=scope)
    )
    service.note_account_event(
        db, user, "api_key.create", ip=ratelimit.client_key(request), name=(name.strip()[:64] or "api key"), scope=scope
    )
    db.commit()
    # show the full key exactly once
    return templates.TemplateResponse(request, "account.html", _account_ctx(user, db, new_key=full))


@router.post("/account/apps/{token_id}/revoke")
def connected_app_revoke(request: Request, token_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    from app import oauth

    oauth.revoke_app(db, user, token_id)
    return RedirectResponse("/account#access", status_code=303)


@router.post("/account/api-keys/{key_id}/delete")
def api_key_delete(request: Request, key_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    from app.models import ApiKey

    key = db.get(ApiKey, key_id)
    if key and key.user_id == user.id:
        service.note_account_event(db, user, "api_key.revoke", ip=ratelimit.client_key(request), name=key.name)
        db.delete(key)
        db.commit()
    return RedirectResponse("/account", status_code=303)


@router.post("/account/password")
def change_password(request: Request, db: Session = Depends(get_db), current: str = Form(...), new: str = Form(...)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    ok, _ = security.verify_password(current, user.password_hash)
    error = None
    if not ok:
        error = "Your current password isn't right."
    elif len(new) < 8:
        error = "Use a new password of at least 8 characters."
    if error:
        return templates.TemplateResponse(request, "account.html", _account_ctx(user, db, error=error), status_code=422)
    user.password_hash = security.hash_password(new)
    _revoke_oauth_tokens(db, user)  # connected apps must be approved again
    service.note_account_event(db, user, "auth.password", ip=ratelimit.client_key(request))
    db.commit()
    return RedirectResponse("/account?pwok=1#account", status_code=303)


@router.post("/account/private-network")
def toggle_private_network(request: Request, db: Session = Depends(get_db), enabled: str = Form("")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    service.set_private_network(db, user, enabled == "on")
    return RedirectResponse("/account?saved=private-network", status_code=303)


_ERROR_STEPS = {
    "create": "creating it",
    "await_ready": "starting it for the first time",
    "rebuild": "rebuilding it",
    "resize": "resizing it",
    "rollback": "restoring a snapshot",
    "restore_backup": "restoring a backup",
    "start": "powering it on",
    "wake": "waking it",
    "stop": "powering it off",
    "sleep": "putting it to sleep",
    "reboot": "rebooting it",
    "auto_restart": "restarting it",
    "destroy": "deleting it",
    "suspend": "suspending it",
    "unsuspend": "restoring it after a suspension",
}
_JOB_RE = re.compile(r"^job instance\.([a-z_]+) dead after (\d+) attempts")


def error_summary(instance: Instance) -> str:
    """A customer-safe sentence for an errored server: which step failed, never the raw job
    text (that can carry hypervisor internals; admins see it separately)."""
    m = _JOB_RE.match(instance.error or "")
    step = _ERROR_STEPS.get(m.group(1), "running the last action") if m else "running the last action"
    tries = f" after {m.group(2)} attempts" if m else ""
    return (
        f"Something went wrong while {step}{tries}. Try the action again; if it keeps failing, "
        f"contact {get_settings().CONTACT_EMAIL} and mention {instance.label}."
    )


def _ssh_mapping(instance: Instance) -> EdgeMapping | None:
    """The platform's SSH forward (edge tcp:<public port> -> :22), there once provisioning lands it."""
    return next((m for m in instance.edge_mappings if m.protocol == "tcp" and m.target_port == 22), None)


def public_hostname(instance: Instance) -> str:
    """The server's public name as the pages show it: the provisioned FQDN, else <label>.<base domain>."""
    return instance.hostname or f"{instance.label}.{get_settings().BASE_DOMAIN}"


def ssh_endpoint(instance: Instance) -> str:
    """The public SSH endpoint as the server page shows it (edge host:port); an em dash before the forward exists."""
    ssh_map = _ssh_mapping(instance)
    return f"{get_settings().EDGE_HOST}:{ssh_map.public_port}" if ssh_map else "—"


def _server_type(instance: Instance) -> str:
    """server | container | app | game — the family a server belongs to, grouped the way the
    create picker groups images (containers by virt first, then games and apps by image category)."""
    if instance.virt == "lxc":
        return "container"
    if instance.image.category == "game" or instance.image.lgsm_game:
        return "game"
    if instance.image.category == "app":
        return "app"
    return "server"


def _aware_utc(dt: datetime | None) -> datetime | None:
    """timezone=True columns come back naive from sqlite — those are UTC (as _app_install_secs treats them)."""
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=UTC)


def _server(instance: Instance) -> dict:
    s = get_settings()
    label, tone = STATUS_TONE.get(instance.status, (instance.status, "idle"))
    ssh_map = _ssh_mapping(instance)
    return {
        "id": instance.id,
        "label": instance.label,
        "hostname": public_hostname(instance),
        "status": instance.status,
        "status_label": label,
        "tone": tone,
        "ipv4": instance.ip.address if instance.ip else "—",  # private VLAN IP (internal only)
        "ssh": ssh_endpoint(instance),  # public SSH endpoint
        "ssh_port": ssh_map.public_port if ssh_map else None,  # the port that endpoint carries, for copy widgets
        "plan": instance.plan.slug,
        "image": instance.image.slug,
        "plan_name": instance.plan.name,
        "image_name": instance.image.name,
        # an errored server says what failed in plain words; the raw job text is for admins only
        "error_summary": error_summary(instance) if instance.status == states.ERROR else "",
        "error_detail": (instance.error or "") if instance.status == states.ERROR else "",
        "virt": instance.virt,
        "type": _server_type(instance),
        "vmid": instance.vmid or "—",
        "created_at": _aware_utc(instance.created_at),
        "busy": instance.status
        in {
            states.PROVISIONING,
            states.BOOTING,
            states.STARTING,
            states.STOPPING,
            states.REBOOTING,
            states.REBUILDING,
            states.RESIZING,
            states.RESTORING,
            states.DESTROYING,
        },
        "running": instance.status == states.RUNNING,
        "domains": [service.domain_json(r) for r in instance.http_routes if r.kind == "custom"],
        "domains_need_update": service.domains_need_update(instance),
        "tls_passthrough": instance.tls_passthrough,
        "ports": [
            service.port_json(m, instance.hostname or s.EDGE_HOST)
            for m in sorted(instance.edge_mappings, key=lambda m: m.public_port)
        ],
        "deploy": service.deploy_info(instance),
        "connect": service.connect_info(instance),
        "image_guidance": instance.image.guidance,
        "transfer": usage.transfer_json(instance),
        "backups_enabled": instance.backups_enabled,
        "last_backup_at": instance.last_backup_at,
        "gated": instance.gated,
        "protected": instance.protected,  # delete protection (service.set_protection)
        "notes": instance.notes or "",
        "tags": list(instance.tags or []),
        "previews_enabled": instance.previews_enabled,
        "user_data": instance.user_data or "",  # read-only view of the applied cloud-config
        "auto_snapshots": instance.auto_snapshots,
        "restart_enabled": instance.restart_enabled,
        "restart_at": instance.restart_at or "",
        "autosleep_days": instance.autosleep_days or 0,
        "autosleep_choices": sorted(({1, 2, 3, 5, 7, 14, 30} | {instance.autosleep_days or 0}) - {0}),
        "slept_at": instance.slept_at,
        "sleeping": instance.status == states.SLEEPING,
        "waking": autosleep.waking(instance),
        "monitor_id": instance.poppaping_monitor_id,
        "app_install_secs": _app_install_secs(instance),
        "addons_url": f"{s.PUBLIC_URL.rstrip('/')}/setup.sh",
        "pushdeploy_remote": (
            f"ssh://{s.SSH_LOGIN_USER}@{s.EDGE_HOST}:{ssh_map.public_port}/srv/site.git" if ssh_map else None
        ),
        # copy-paste one-liners run from the user's own machine (installer executes on the VM over SSH)
        "addon_setup": {
            name: (
                f"ssh -p {ssh_map.public_port} {s.SSH_LOGIN_USER}@{s.EDGE_HOST} "
                f'"curl -fsSL {s.PUBLIC_URL.rstrip("/")}/setup.sh | bash -s {name}"'
                if ssh_map
                else None
            )
            for name in ("docker", "pushdeploy", "domains")
        },
        # what the server reports about itself (stats add-on), plus the command that sets it up
        "guest": {
            **guest.status(instance),
            "seen": _aware_utc(instance.guest_seen_at),
            "setup": service.guest_setup_command(instance),
            "setup_local": service.guest_setup_command(instance, local=True),
        },
    }


# first-boot pull+setup window for one-click apps (minutes) — display heuristic like the game one
APP_INSTALL_MINUTES = {"ollama-webui": 10, "nextcloud": 6, "jellyfin": 5, "wordpress": 4, "ghost": 4}
APP_INSTALL_DEFAULT = 4


def _app_install_secs(instance: Instance) -> int:
    """Seconds left in an app's estimated first-boot setup (0 for non-apps / elapsed)."""
    if instance.image.category != "app" or instance.status != states.RUNNING or not instance.created_at:
        return 0
    mins = APP_INSTALL_MINUTES.get(instance.image.slug, APP_INSTALL_DEFAULT)
    created = instance.created_at if instance.created_at.tzinfo else instance.created_at.replace(tzinfo=UTC)
    return max(0, int(mins * 60 - (utcnow() - created).total_seconds()))


SPARK_POINTS = 40  # CPU samples drawn per server on the list (one per reconciler pass)


def _cpu_sparks(db: Session, ids: list[int]) -> dict[int, dict]:
    """A small CPU trace per server for the list: the last SPARK_POINTS usage samples of the
    past three hours as SVG polyline points in a 100 x 24 box (scaled to the trace's own peak),
    plus the latest value in percent.
    One indexed query for the whole list; a server with fewer than two samples has no trace."""
    if not ids:
        return {}
    since = utcnow() - timedelta(hours=3)
    rows = db.execute(
        select(UsageSample.instance_id, UsageSample.cpu)
        .where(UsageSample.instance_id.in_(ids), UsageSample.sampled_at >= since)
        .order_by(UsageSample.id)
    ).all()
    series: dict[int, list[float]] = {}
    for iid, cpu in rows:
        series.setdefault(iid, []).append(min(max(cpu or 0.0, 0.0), 1.0))
    out = {}
    for iid, vals in series.items():
        vals = vals[-SPARK_POINTS:]
        if len(vals) < 2:
            continue
        step = 100 / (len(vals) - 1)
        # scaled to the trace's own peak (never tighter than 25%), so a quiet server still shows its shape
        top = max(max(vals), 0.25)
        pts = " ".join(f"{i * step:.1f},{22 - v / top * 20:.1f}" for i, v in enumerate(vals))
        out[iid] = {"points": pts, "last": round(vals[-1] * 100)}
    return out


def _servers_and_stats(user: User, db: Session):
    rows = db.scalars(
        select(Instance)
        .where(Instance.user_id == user.id, Instance.status.notin_(states.TERMINAL_STATES))
        .order_by(Instance.id)
    ).all()
    servers = [_server(i) for i in rows]
    stats = {
        "total": len(servers),
        "running": sum(1 for b in servers if b["running"]),
        "limit": user.max_instances,
        # plan sizes tallied against the account quotas — the same live set create_server enforces against
        "vcpus_used": sum(i.plan.vcpus for i in rows),
        "vcpus_limit": user.max_vcpus,
        "disk_used_gb": sum(i.plan.disk_gb for i in rows),
        "disk_limit_gb": user.max_disk_gb,
        # the overview strip and the per-row CPU traces (display only)
        "sleeping": sum(1 for b in servers if b["sleeping"]),
        "attention": sum(1 for b in servers if b["status"] == states.ERROR),
        "sparks": _cpu_sparks(db, [i.id for i in rows if i.status == states.RUNNING]),
    }
    return servers, stats


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    servers, stats = _servers_and_stats(user, db)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"user": user, "servers": servers, "stats": stats, "base_domain": get_settings().BASE_DOMAIN},
    )


@router.get("/servers/cards", response_class=HTMLResponse)
def servers_cards(request: Request, db: Session = Depends(get_db)):
    """Live fragment the dashboard grid polls: the cards + an out-of-band tally update."""
    user = _require(request, db)
    if not user:
        return HTMLResponse("", status_code=204)
    servers, stats = _servers_and_stats(user, db)
    return templates.TemplateResponse(request, "_grid_live.html", {"servers": servers, "stats": stats})


@router.get("/new", response_class=HTMLResponse)
def new_form(request: Request, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    return templates.TemplateResponse(request, "new.html", _new_ctx(db, user, error=None))


def _new_ctx(db: Session, user: User, **extra) -> dict:
    """Create-page context: plans (each with a `fits` verdict against what's left on the
    host), images, and the remaining capacity line. Unknown capacity = every plan fits."""
    plans = db.scalars(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price_cents)).all()
    avail = capacity.available(db)
    plan_fits = {p.slug: avail is None or capacity.plan_fits(avail, p) for p in plans}
    live = service.live_servers(db, user)  # the same live set create_server enforces the quota against
    ctx = {
        "user": user,
        "usage": {
            "servers": len(live),
            "servers_limit": user.max_instances,
            "vcpus": sum(i.plan.vcpus for i in live),
            "vcpus_limit": user.max_vcpus,
            "disk_gb": sum(i.plan.disk_gb for i in live),
            "disk_limit_gb": user.max_disk_gb,
        },
        "plans": plans,
        "plan_fits": plan_fits,
        "default_plan": next((p.slug for p in plans if plan_fits[p.slug]), None),
        "capacity": {"vcpus": max(avail["vcpus"], 0), "ram_gb": max(avail["memory_mb"], 0) // 1024} if avail else None,
        "images": _picker_images(db, user),
        "certs_week": _certs_this_week(db),
    }
    ctx.update(extra)
    return ctx


def _picker_images(db: Session, user: User) -> list[Image]:
    """Create-picker images: every active platform image plus the user's own active private
    ones (category 'custom'). Other members' private images never render for anyone."""
    return db.scalars(
        select(Image)
        .where(Image.status == "active", or_(Image.owner_id.is_(None), Image.owner_id == user.id))
        .order_by(Image.id)
    ).all()


def _certs_this_week(db: Session) -> int:
    """Estimate of Let's Encrypt certs issued for *.<BASE_DOMAIN> in the last 7 days — one per
    end-to-end-TLS server created (renewals not counted). Surfaced so users see how much of the
    50-certs/week LE limit is in play before turning the toggle on."""
    from datetime import datetime, timedelta

    from sqlalchemy import func

    since = datetime.now(UTC) - timedelta(days=7)
    return (
        db.scalar(
            select(func.count())
            .select_from(Instance)
            .where(Instance.tls_passthrough.is_(True), Instance.created_at >= since)
        )
        or 0
    )


@router.post("/new")
def new_submit(
    request: Request,
    db: Session = Depends(get_db),
    label: str = Form(...),
    plan: str = Form(...),
    image: str = Form(...),
    public_key: str = Form(""),
    key_name: str = Form(""),
    tls_e2e: str = Form(""),
    encrypt: str = Form(""),
    user_data: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    err = None
    if public_key.strip():  # optional inline SSH key — added to the account before provisioning
        try:
            service.add_ssh_key(db, user, key_name or "key", public_key)
        except service.ServiceError as e:
            err = e.message
    if not err:
        # one source of truth: same validation/quotas/name-collision rules as the API + MCP
        try:
            created = service.create_server(
                db,
                user,
                label,
                plan,
                image,
                tls_passthrough=bool(tls_e2e),
                encrypted=bool(encrypt),
                user_data=user_data,
            )
        except service.ServiceError as e:
            err = e.message
    if err:
        return templates.TemplateResponse(
            request,
            "new.html",
            # keep the pasted cloud-config on a validation error
            _new_ctx(db, user, error=err, user_data=user_data),
            status_code=422,
        )
    return RedirectResponse(f"/servers/{created['id']}", status_code=303)


# ---- setup guide (post-join wizard; also reachable from the dashboard empty state + Account) ----
# Progress is session-only: `welcome_done` flips when the user finishes/dismisses the final step,
# `welcome_server` remembers the server the wizard created so its page shows the "what next" panel.
WELCOME_GROUPS = (
    ("app", "Web app", "Comes up configured and serving a website."),
    ("os", "Blank Linux server", "Plain Linux with root access. Install what you need."),
    ("game", "Game server", "The game is installed and its ports are published."),
)
WELCOME_GROUP_MAX = 4  # short list; the full form has everything


def _welcome_plan(image: Image, plans: list[Plan]) -> Plan | None:
    """The plan the wizard uses for an image: its recommended plan, else the cheapest one whose disk
    fits the image (create_server enforces the same disk rule)."""
    by_slug = {p.slug: p for p in plans}
    if image.default_plan and image.default_plan in by_slug:
        return by_slug[image.default_plan]
    return next((p for p in plans if p.disk_gb >= image.min_disk_gb), plans[0] if plans else None)


def _welcome_images(db: Session, user: User) -> list[dict]:
    plans = db.scalars(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price_cents)).all()
    groups = []
    for key, heading, blurb in WELCOME_GROUPS:
        # curated: platform images only (no private ones), VMs only — containers live on the full form
        imgs = [
            im for im in _picker_images(db, user) if im.category == key and im.virt != "lxc" and im.owner_id is None
        ]
        rows = []
        for im in imgs[:WELCOME_GROUP_MAX]:
            plan = _welcome_plan(im, plans)
            rows.append({"slug": im.slug, "name": im.name, "blurb": im.blurb or "", "plan": plan})
        if rows:
            groups.append({"key": key, "heading": heading, "blurb": blurb, "images": rows})
    return groups


def _welcome_ctx(request: Request, user: User, db: Session, step: int, **extra) -> dict:
    has_servers = bool(service.live_servers(db, user))
    if has_servers:
        step = 3  # anyone with a server only needs the "what next" checklist
    ctx = {
        "user": user,
        "step": step,
        "has_servers": has_servers,
        "groups": _welcome_images(db, user) if step == 2 else [],
        "error": None,
        "key_error": None,
        "label": "",
        "base_domain": get_settings().BASE_DOMAIN,
        "edge_host": get_settings().EDGE_HOST,
        "welcome_server": request.session.get("welcome_server"),
    }
    ctx.update(extra)
    return ctx


@router.get("/welcome", response_class=HTMLResponse)
def welcome(request: Request, db: Session = Depends(get_db), step: int = 1):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    step = step if step in (1, 2, 3) else 1
    return templates.TemplateResponse(request, "welcome.html", _welcome_ctx(request, user, db, step))


@router.post("/welcome/key")
def welcome_key(request: Request, db: Session = Depends(get_db), name: str = Form(""), public_key: str = Form("")):
    """Step 1: same validation as the Account page's key form (service.add_ssh_key)."""
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.add_ssh_key(db, user, name or "key", public_key)
    except service.ServiceError as e:
        return templates.TemplateResponse(
            request, "welcome.html", _welcome_ctx(request, user, db, 1, key_error=e.message), status_code=422
        )
    return RedirectResponse("/welcome?step=2", status_code=303)


@router.post("/welcome/server")
def welcome_server(request: Request, db: Session = Depends(get_db), label: str = Form(""), image: str = Form("")):
    """Step 2: name + image; the plan is the image's recommended one, everything else is the
    platform default. Goes through service.create_server like the full form and the API."""
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    err = None
    plans = db.scalars(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price_cents)).all()
    im = next((i for i in _picker_images(db, user) if i.slug == image and i.owner_id is None), None)
    plan = _welcome_plan(im, plans) if im else None
    if not im or not plan:
        err = "Pick an image from the list."
    else:
        try:
            created = service.create_server(db, user, label, plan.slug, im.slug)
        except service.ServiceError as e:
            err = e.message
    if err:
        return templates.TemplateResponse(
            request, "welcome.html", _welcome_ctx(request, user, db, 2, error=err, label=label), status_code=422
        )
    request.session["welcome_server"] = created["id"]
    return RedirectResponse(f"/servers/{created['id']}", status_code=303)


@router.post("/welcome/done")
def welcome_done(request: Request, db: Session = Depends(get_db), next: str = Form("/")):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    request.session["welcome_done"] = True
    request.session.pop("welcome_server", None)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.get("/servers/{instance_id}", response_class=HTMLResponse)
def server_detail(request: Request, instance_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        return HTMLResponse("Not found", status_code=404)
    events = db.scalars(select(Event).where(Event.instance_id == instance_id).order_by(Event.id.desc()).limit(8)).all()
    s = get_settings()
    ssh_map = next((m for m in instance.edge_mappings if m.protocol == "tcp" and m.target_port == 22), None)
    access = {
        "web_url": f"https://{instance.hostname}" if instance.hostname else None,
        "ssh_cmd": (f"ssh -p {ssh_map.public_port} {s.SSH_LOGIN_USER}@{s.EDGE_HOST}" if ssh_map else None),
        "ssh_jump": service.ssh_jump(instance),
        "ssh_port": ssh_map.public_port if ssh_map else None,
        "key_names": [k.name for k in user.ssh_keys],
        "edge_host": s.EDGE_HOST,
    }
    snapshots, snapshots_err = [], None
    try:
        snapshots = [
            {"name": s["name"], "descr": s["description"], "auto": s["auto"]}
            for s in service.list_snapshots(db, user, instance.id)
        ]
    except service.ServiceError as e:
        snapshots_err = e.message
    backups, backups_err = [], None
    if instance.vmid and instance.backups_enabled:
        try:
            backups = service.list_backups(db, user, instance.id)
        except service.ServiceError as e:
            backups_err = e.message
    return templates.TemplateResponse(
        request,
        "server.html",
        {
            "user": user,
            "b": _server(instance),
            # plan numbers for the summary panel (display only)
            "spec": {
                "vcpus": instance.plan.vcpus,
                "memory_gb": instance.plan.memory_mb // 1024,
                "disk_gb": instance.plan.disk_gb,
            },
            # CPU trace for the summary panel (running servers with samples only)
            "spark": _cpu_sparks(db, [instance.id]).get(instance.id) if instance.status == states.RUNNING else None,
            "events": events,
            "access": access,
            "snapshots": snapshots,
            "derr": request.query_params.get("derr", ""),
            "client_ip": _client_ipv4(request),
            "merr": request.query_params.get("merr", ""),
            "perr": request.query_params.get("perr", ""),
            "ierr": request.query_params.get("ierr", ""),
            "berr": request.query_params.get("berr", ""),
            "aerr": request.query_params.get("aerr", ""),
            "saved": SAVED_MESSAGES.get(request.query_params.get("saved", ""), ""),
            "snapshots_err": snapshots_err,
            # "save as image": VMs only, and only from a settled power state
            "can_save_image": service.virt_supports(instance.virt, "save_image")
            and states.can_enqueue("image.save", instance.status),
            "max_user_ports": get_settings().MAX_USER_PORTS,
            "partner_on": bool(get_settings().WARPYARD_POPPAPING_PARTNER_SECRET),
            "backups": backups,
            "backups_err": backups_err,
            "ai_available": aihub.enabled(),
            # setup guide, step 3: shown on the server the wizard created until dismissed
            "show_next": request.session.get("welcome_server") == instance.id
            and not request.session.get("welcome_done"),
        },
    )


@router.post("/servers/{instance_id}/domains")
def server_domain_add(request: Request, instance_id: int, db: Session = Depends(get_db), hostname: str = Form(...)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.add_domain(db, user, instance_id, hostname)
    except service.ServiceError as e:
        return RedirectResponse(f"/servers/{instance_id}?derr={quote(e.message)}#domains", status_code=303)
    return RedirectResponse(f"/servers/{instance_id}#domains", status_code=303)


def _back(instance_id: int, tab: str, err_key: str = "", message: str = "", saved: str = "") -> RedirectResponse:
    """Back to a server tab: with the error in the tab's flash key, or with a saved-toast key."""
    query = f"?{err_key}={quote(message)}" if message else (f"?saved={saved}" if saved else "")
    return RedirectResponse(f"/servers/{instance_id}{query}#{tab}", status_code=303)


# settings that save on change announce it after the reload (fixed messages, never echoed input)
SAVED_MESSAGES = {
    "restart": "Nightly restart saved.",
    "autosleep": "Auto-sleep saved.",
    "previews": "Branch previews saved.",
    "auto-snapshots": "Automatic snapshots saved.",
    "backups": "Nightly backups saved.",
    "gate": "Access protection saved.",
    "protection": "Delete protection saved.",
    "metadata": "Notes and tags saved.",
    "private-network": "Private network saved.",
}


def error_page(request: Request, status: int, title: str, message: str, user: User | None = None) -> HTMLResponse:
    """A branded error page (anonymous visitors get the auth frame, members the console shell)."""
    return templates.TemplateResponse(
        request, "error.html", {"user": user, "title": title, "message": message}, status_code=status
    )


@router.post("/servers/{instance_id}/domains/delete")
def server_domain_delete(request: Request, instance_id: int, db: Session = Depends(get_db), hostname: str = Form(...)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.remove_domain(db, user, instance_id, hostname)
    except service.ServiceError as e:
        return _back(instance_id, "domains", "derr", e.message)
    return _back(instance_id, "domains")


@router.get("/servers/{instance_id}/controls", response_class=HTMLResponse)
def server_controls(request: Request, instance_id: int, db: Session = Depends(get_db)):
    """Live fragment the detail page polls: power controls + an out-of-band status chip."""
    user = _require(request, db)
    if not user:
        return HTMLResponse("", status_code=204)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        return HTMLResponse("", status_code=204)
    return templates.TemplateResponse(request, "_server_controls.html", {"b": _server(instance)})


def _owned_running(request: Request, db: Session, instance_id: int) -> tuple[User | None, Instance | None]:
    user = _require(request, db)
    if not user:
        return None, None
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        return user, None
    return user, instance


@router.post("/servers/{instance_id}/ports")
def server_port_open(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    protocol: str = Form(...),
    port: str = Form(...),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.open_port(db, user, instance_id, protocol, port)
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return RedirectResponse(f"/servers/{instance_id}#access", status_code=303)


def _client_ipv4(request: Request) -> str:
    """The visitor's address when it is IPv4 (what a firewall rule takes), else ''."""
    ip = ratelimit.client_key(request)
    return ip if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip or "") else ""


@router.post("/servers/{instance_id}/ports/access")
def port_access(
    instance_id: int,
    request: Request,
    db: Session = Depends(get_db),
    mapping_id: str = Form(""),
    allow_from: str = Form(""),
):
    user = current_user(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_port_access(db, user, instance_id, mapping_id, allow_from)
    except service.ServiceError as e:
        return RedirectResponse(f"/servers/{instance_id}?perr={quote(e.message)}#access", status_code=303)
    return RedirectResponse(f"/servers/{instance_id}#access", status_code=303)


@router.post("/servers/{instance_id}/ports/delete")
def server_port_close(request: Request, instance_id: int, db: Session = Depends(get_db), mapping_id: str = Form(...)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.close_port(db, user, instance_id, mapping_id)
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return _back(instance_id, "access")


@router.post("/servers/{instance_id}/snapshot")
def snapshot_create(request: Request, instance_id: int, db: Session = Depends(get_db), name: str = Form("")):
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.create_snapshot(db, user, instance_id, name)
        except service.ServiceError as e:
            return _back(instance_id, "snapshots", "ierr", e.message)
    return _back(instance_id, "snapshots")


@router.post("/servers/{instance_id}/snapshot/{snapname}/delete")
def snapshot_delete(request: Request, instance_id: int, snapname: str, db: Session = Depends(get_db)):
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.delete_snapshot(db, user, instance_id, snapname)
        except service.ServiceError as e:
            return _back(instance_id, "snapshots", "ierr", e.message)
    return _back(instance_id, "snapshots")


@router.post("/servers/{instance_id}/snapshot/{snapname}/rollback")
def snapshot_rollback(request: Request, instance_id: int, snapname: str, db: Session = Depends(get_db)):
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.rollback_snapshot(db, user, instance_id, snapname)
        except service.ServiceError as e:
            return _back(instance_id, "snapshots", "ierr", e.message)
    return _back(instance_id, "snapshots")


@router.post("/servers/{instance_id}/save-image")
def save_image(request: Request, instance_id: int, db: Session = Depends(get_db), name: str = Form("")):
    """Save the server as a private image (async job). Lands back on the Snapshots tab; the
    image itself shows up under Account → Images."""
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.save_server_image(db, user, instance_id, name)
        except service.ServiceError as e:
            return RedirectResponse(f"/servers/{instance_id}?ierr={quote(e.message)}#snapshots", status_code=303)
    return RedirectResponse("/account#images", status_code=303)


@router.post("/account/images/{slug}/delete")
def account_image_delete(request: Request, slug: str, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.delete_image(db, user, slug)
    except service.ServiceError as e:
        return RedirectResponse(f"/account?imgerr={quote(e.message)}#images", status_code=303)
    return RedirectResponse("/account#images", status_code=303)


@router.post("/servers/{instance_id}/auto-snapshots")
def auto_snapshots_toggle(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    enabled: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_auto_snapshots(db, user, instance_id, enabled == "on")
    except service.ServiceError as e:
        return _back(instance_id, "snapshots", "ierr", e.message)
    return _back(instance_id, "snapshots", saved="auto-snapshots")


@router.post("/servers/{instance_id}/backups/toggle")
def backups_toggle(request: Request, instance_id: int, db: Session = Depends(get_db)):
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.set_backups(db, user, instance_id, not instance.backups_enabled)
        except service.ServiceError as e:
            return _back(instance_id, "backups", "berr", e.message)
        return _back(instance_id, "backups", saved="backups")
    return _back(instance_id, "backups")


@router.post("/servers/{instance_id}/backups/now")
def backups_now(request: Request, instance_id: int, db: Session = Depends(get_db)):
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.backup_now(db, user, instance_id)
        except service.ServiceError as e:
            return _back(instance_id, "backups", "berr", e.message)
    return RedirectResponse(f"/servers/{instance_id}#backups", status_code=303)


@router.post("/servers/{instance_id}/backups/restore")
def backups_restore(request: Request, instance_id: int, db: Session = Depends(get_db), volid: str = Form(...)):
    user, instance = _owned_running(request, db, instance_id)
    if not user:
        return _login_redirect(request)
    if instance:
        try:
            service.restore_backup(db, user, instance_id, volid)
        except service.ServiceError as e:
            return _back(instance_id, "backups", "berr", e.message)
    return RedirectResponse(f"/servers/{instance_id}#backups", status_code=303)


@router.get("/servers/{instance_id}/metrics.json")
def server_metrics(request: Request, instance_id: int, timeframe: str = "hour", db: Session = Depends(get_db)):
    """CPU/memory/network history for the owner's server (feeds the Metrics tab charts)."""
    user = _require(request, db)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        return JSONResponse(service.server_metrics(db, user, instance_id, timeframe))
    except service.ServiceError as e:
        if e.status == 502:
            return JSONResponse({"error": "unavailable"}, status_code=502)
        raise HTTPException(e.status, e.message) from e


@router.get("/servers/{instance_id}/guest.json")
def server_guest_stats(request: Request, instance_id: int, timeframe: str = "hour", db: Session = Depends(get_db)):
    """Memory/disk history the server reports about itself (the Metrics tab's lower charts)."""
    user = _require(request, db)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        return JSONResponse(service.guest_stats(db, user, instance_id, timeframe))
    except service.ServiceError as e:
        raise HTTPException(e.status, e.message) from e


@router.post("/servers/{instance_id}/monitor")
def monitor_create(request: Request, instance_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        raise HTTPException(404)
    # this form is only offered to users who already connected a PoppaPing key — never
    # provision an account from here (that's the one-click /monitor/enable button)
    if not user.poppaping_api_key or instance.poppaping_monitor_id:
        return RedirectResponse(f"/servers/{instance_id}#monitoring", status_code=303)
    try:
        service.enable_monitoring(db, user, instance_id)
    except service.ServiceError as e:
        return RedirectResponse(f"/servers/{instance_id}?merr={quote(e.message)}#monitoring", status_code=303)
    return RedirectResponse(f"/servers/{instance_id}#monitoring", status_code=303)


@router.post("/servers/{instance_id}/monitor/enable")
def monitor_enable(request: Request, instance_id: int, db: Session = Depends(get_db)):
    """True one-click: no PoppaPing account needed — provision one for the user's email via
    the partner endpoint, store the key, then monitor this server."""
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        raise HTTPException(404)
    try:
        service.enable_monitoring(db, user, instance_id)
    except service.ServiceError as e:
        return RedirectResponse(f"/servers/{instance_id}?merr={quote(e.message)}#monitoring", status_code=303)
    return RedirectResponse(f"/servers/{instance_id}#monitoring", status_code=303)


@router.get("/servers/{instance_id}/monitor/data.json")
def monitor_data(request: Request, instance_id: int, period: str = "24h", db: Session = Depends(get_db)):
    """Uptime + response-time history for the Monitoring tab charts (owner-gated)."""
    user = _require(request, db)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if period not in service.MONITOR_PERIODS:
        period = "24h"
    try:
        return JSONResponse(service.monitoring_data(db, user, instance_id, period))
    except service.ServiceError as e:
        if e.status == 502:
            return JSONResponse({"error": "unavailable"}, status_code=502)
        if e.status == 404:
            return JSONResponse({"error": "not_monitored"}, status_code=404)
        raise HTTPException(e.status, e.message) from e


@router.post("/servers/{instance_id}/monitor/delete")
def monitor_delete(request: Request, instance_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        raise HTTPException(404)
    try:
        service.disable_monitoring(db, user, instance_id)
    except service.ServiceError as e:
        return _back(instance_id, "monitoring", "merr", e.message)
    return _back(instance_id, "monitoring")


@router.post("/servers/{instance_id}/restart-schedule")
def restart_schedule(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    enabled: str = Form(""),
    at: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    # a malformed time is dropped (the form's <input type=time> makes it near-impossible)
    valid_at = at if service.RESTART_AT_RE.match(at or "") else None
    try:
        service.set_restart_schedule(db, user, instance_id, enabled == "on", valid_at)
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return _back(instance_id, "access", saved="restart")


@router.post("/servers/{instance_id}/autosleep")
def autosleep_toggle(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    enabled: str = Form(""),
    days: str = Form("7"),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_autosleep(db, user, instance_id, days if enabled == "on" else 0)
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return _back(instance_id, "access", saved="autosleep")


@router.post("/servers/{instance_id}/previews")
def previews_toggle(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    enabled: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_previews(db, user, instance_id, enabled == "on")
    except service.ServiceError as e:
        return _back(instance_id, "addons", "aerr", e.message)
    return _back(instance_id, "addons", saved="previews")


@router.post("/servers/{instance_id}/gate")
def gate_toggle(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    enabled: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_gate(db, user, instance_id, enabled == "on")
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return _back(instance_id, "access", saved="gate")


@router.post("/servers/{instance_id}/metadata")
def metadata_save(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    notes: str = Form(""),
    tags: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_metadata(db, user, instance_id, notes=notes, tags=tags)
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return _back(instance_id, "access", saved="metadata")


@router.post("/servers/{instance_id}/protection")
def protection_toggle(
    request: Request,
    instance_id: int,
    db: Session = Depends(get_db),
    enabled: str = Form(""),
):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.set_protection(db, user, instance_id, enabled == "on")
    except service.ServiceError as e:
        return _back(instance_id, "access", "perr", e.message)
    return _back(instance_id, "access", saved="protection")


def _resize_quota_error(db: Session, user: User, instance: Instance, new_plan: Plan) -> str | None:
    """Would resizing this instance to new_plan exceed the user's quota? (delta vs others)"""
    others = db.scalars(
        select(Instance).where(
            Instance.user_id == user.id,
            Instance.id != instance.id,
            Instance.status.notin_(states.TERMINAL_STATES),
        )
    ).all()
    vcpus = sum(i.plan.vcpus for i in others) + new_plan.vcpus
    disk = sum(i.plan.disk_gb for i in others) + new_plan.disk_gb
    if vcpus > user.max_vcpus or disk > user.max_disk_gb:
        return "That plan would exceed your account limits. Pick a smaller plan, or ask an admin to raise your limits."
    return None


@router.get("/servers/{instance_id}/resize", response_class=HTMLResponse)
def resize_form(request: Request, instance_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        return HTMLResponse("Not found", status_code=404)
    # only bigger-or-equal-disk plans (disk is grow-only), excluding the current one
    options = db.scalars(
        select(Plan).where(Plan.is_active.is_(True), Plan.disk_gb >= instance.plan.disk_gb).order_by(Plan.price_cents)
    ).all()
    options = [p for p in options if p.id != instance.plan_id]
    return templates.TemplateResponse(
        request,
        "resize.html",
        {"user": user, "b": _server(instance), "current": instance.plan, "options": options, "error": None},
    )


@router.post("/servers/{instance_id}/resize")
def resize_submit(request: Request, instance_id: int, db: Session = Depends(get_db), plan: str = Form(...)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    if not instance or instance.user_id != user.id:
        return HTMLResponse("Not found", status_code=404)
    new_plan = db.scalar(select(Plan).where(Plan.slug == plan, Plan.is_active.is_(True)))
    err = None
    if new_plan is None or new_plan.id == instance.plan_id:
        err = "Pick a different plan."
    elif new_plan.disk_gb < instance.plan.disk_gb:
        err = "A server's disk can only grow, not shrink."
    elif not states.can_enqueue("instance.resize", instance.status):
        err = f"Can't resize a server that's {instance.status}."
    else:
        err = _resize_quota_error(db, user, instance, new_plan)
    if not err:
        try:
            service.require_writable(db)  # this route enqueues directly, so it guards itself
            if not service.resize_fits(db, instance, new_plan):
                raise service.capacity_error()
        except service.ServiceError as e:
            err = e.message
    if err:
        options = db.scalars(
            select(Plan)
            .where(Plan.is_active.is_(True), Plan.disk_gb >= instance.plan.disk_gb)
            .order_by(Plan.price_cents)
        ).all()
        options = [p for p in options if p.id != instance.plan_id]
        return templates.TemplateResponse(
            request,
            "resize.html",
            {"user": user, "b": _server(instance), "current": instance.plan, "options": options, "error": err},
            status_code=422,
        )
    try:
        queue.enqueue(db, "instance.resize", instance_id=instance.id, payload={"plan_id": new_plan.id})
    except queue.JobConflict as e:
        raise HTTPException(409, str(e)) from e
    db.add(
        Event(
            user_id=user.id,
            instance_id=instance.id,
            action="instance.resize",
            status="started",
            detail={"to": new_plan.slug},
        )
    )
    db.commit()
    return RedirectResponse(f"/servers/{instance.id}", status_code=303)


ACTIONS = {
    "start": "instance.start",
    "stop": "instance.stop",
    "reboot": "instance.reboot",
    "rebuild": "instance.rebuild",
    "destroy": "instance.destroy",
}


@router.post("/servers/{instance_id}/{action}", response_class=HTMLResponse)
def server_action(request: Request, instance_id: int, action: str, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    instance = db.get(Instance, instance_id)
    verb = ACTIONS.get(action)
    if not instance or instance.user_id != user.id or not verb:
        return HTMLResponse("Not found", status_code=404)
    # this route enqueues directly (not via service.server_action), so it guards itself. A refusal
    # answers with an error status and a sentence; wy.js shows it as a toast (htmx swaps nothing)
    if settings_store.get("read_only", db=db):
        return PlainTextResponse("Changes are paused for maintenance. Try again when it's over.", status_code=503)
    refusal = service.protection_refusal(instance, verb)
    if refusal:
        return PlainTextResponse(refusal, status_code=409)
    if not states.can_enqueue(verb, instance.status):
        state = STATUS_TONE.get(instance.status, (instance.status, ""))[0].lower()
        return PlainTextResponse(
            f"{instance.label} is {state}, so that can't run right now. Try again in a moment.", status_code=409
        )
    try:
        queue.enqueue(db, verb, instance_id=instance.id)
        db.add(Event(user_id=user.id, instance_id=instance.id, action=verb, status="started", detail={}))
        db.commit()
    except queue.JobConflict:
        db.rollback()
        return PlainTextResponse(
            "Another action is still running on this server. Try again when it finishes.", status_code=409
        )
    # return the updated card fragment for HTMX swap
    db.refresh(instance)
    return templates.TemplateResponse(request, "_card.html", {"b": _server(instance)})


# SSH keys live on the Account page (under API keys). /keys stays as a redirect for old links.
@router.get("/keys")
def keys_page(request: Request):
    return RedirectResponse("/account", status_code=307)


@router.post("/keys")
def keys_add(request: Request, db: Session = Depends(get_db), name: str = Form(...), public_key: str = Form(...)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    try:
        service.add_ssh_key(db, user, name, public_key)
    except service.ServiceError as e:
        return RedirectResponse(f"/account?keyerr={quote(e.message)}", status_code=303)
    return RedirectResponse("/account", status_code=303)


@router.post("/keys/{key_id}/delete")
def keys_delete(request: Request, key_id: int, db: Session = Depends(get_db)):
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    key = db.get(SshKey, key_id)
    if key and key.user_id == user.id:
        db.delete(key)
        db.commit()
    return RedirectResponse("/account", status_code=303)


# ---- platform host metrics: admin-only (node name, CPU model, load, storage are hypervisor
# facts, not a member's business). Non-admins get a 404, not a 403 — don't advertise the page.
@router.get("/host", response_class=HTMLResponse)
def host_page(request: Request, db: Session = Depends(get_db)):
    """Live metrics for the hypervisor that runs the whole tenant fleet."""
    user = _require(request, db)
    if not user:
        return _login_redirect(request)
    if not user.is_admin:
        raise HTTPException(404)
    try:
        ov = hoststats.overview()
    except ProxmoxError:
        ov = None
    return templates.TemplateResponse(request, "host.html", {"user": user, "nav": "host", "ov": ov})


@router.get("/host/overview", response_class=HTMLResponse)
def host_overview(request: Request, db: Session = Depends(get_db)):
    """HTMX poll fragment: stat tiles + (OOB) composition/consumers/storage/VM sections."""
    user = _require(request, db)
    if not user:
        return HTMLResponse("Sign in first.", status_code=401)
    if not user.is_admin:
        return HTMLResponse("Not found", status_code=404)
    try:
        ov = hoststats.overview()
    except ProxmoxError:
        ov = None
    return templates.TemplateResponse(request, "_host_overview.html", {"ov": ov, "oob": True})


@router.get("/host/metrics.json")
def host_metrics(request: Request, timeframe: str = "hour", db: Session = Depends(get_db)):
    """Node CPU/load/memory/network/pressure history (feeds the Host page charts)."""
    user = _require(request, db)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not user.is_admin:
        raise HTTPException(404)
    if timeframe not in hoststats.TIMEFRAMES:
        raise HTTPException(400, "timeframe must be hour, day or week")
    try:
        return JSONResponse(hoststats.series(timeframe))
    except ProxmoxError:
        return JSONResponse({"error": "unavailable"}, status_code=502)


# ---- admin: people (members, quotas, suspension) + platform switches ----
def _admin_or_404(request: Request, db: Session):
    """Admin pages don't exist for anyone else: a member (or a guest) gets a plain 404, so the
    URL reveals nothing. Returns (user, None) to proceed or (None, response) to send."""
    user = _require(request, db)
    if not user:
        return None, _login_redirect(request)
    if not user.is_admin:
        return None, HTMLResponse("Not found", status_code=404)
    return user, None


def _people_flash(request: Request) -> dict:
    return {"flash": request.query_params.get("ok", ""), "flash_err": request.query_params.get("err", "")}


@router.get("/people", response_class=HTMLResponse)
def people_page(request: Request, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    return templates.TemplateResponse(
        request,
        "people.html",
        {
            "user": user,
            "nav": "people",
            "people": service.admin_list_users(db, user),
            "platform": service.platform_settings(db),
            "features": settings_store.FEATURES,
            "windows": maintenance.list_windows(db),
            "now_utc": utcnow().strftime("%Y-%m-%d %H:%M"),
            **_people_flash(request),
        },
    )


@router.post("/people/platform")
def people_platform_save(
    request: Request,
    db: Session = Depends(get_db),
    members_can_invite: str = Form(""),
    maintenance_message: str = Form(""),
    read_only: str = Form(""),
    feature_readonly_keys: str = Form(""),
    feature_delete_protection: str = Form(""),
    feature_notes_tags: str = Form(""),
    feature_site_history: str = Form(""),
    feature_account_activity: str = Form(""),
):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        service.admin_set_platform(
            db,
            user,
            members_can_invite=members_can_invite == "on",
            maintenance_message=maintenance_message,
            read_only=read_only == "on",
            feature_readonly_keys=feature_readonly_keys == "on",
            feature_delete_protection=feature_delete_protection == "on",
            feature_notes_tags=feature_notes_tags == "on",
            feature_site_history=feature_site_history == "on",
            feature_account_activity=feature_account_activity == "on",
        )
    except service.ServiceError as e:
        return RedirectResponse(f"/people?err={quote(e.message)}", status_code=303)
    return RedirectResponse("/people?ok=platform", status_code=303)


@router.post("/people/maintenance")
def people_maintenance_create(
    request: Request,
    db: Session = Depends(get_db),
    starts_at: str = Form(""),
    minutes: int = Form(30),
    message: str = Form(""),
    notify: str = Form(""),
):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        when = datetime.fromisoformat(starts_at).replace(tzinfo=UTC)  # the form field is labelled UTC
        maintenance.create(db, user, when, minutes, message, notify == "on")
    except (ValueError, maintenance.MaintenanceError) as e:
        msg = str(e) if isinstance(e, maintenance.MaintenanceError) else "Enter the start as a date and time (UTC)."
        return RedirectResponse(f"/people?err={quote(msg)}", status_code=303)
    return RedirectResponse("/people?ok=maintenance", status_code=303)


@router.post("/people/maintenance/{window_id}/cancel")
def people_maintenance_cancel(window_id: int, request: Request, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        maintenance.cancel(db, user, window_id)
    except maintenance.MaintenanceError as e:
        return RedirectResponse(f"/people?err={quote(str(e))}", status_code=303)
    return RedirectResponse("/people?ok=maintenance", status_code=303)


@router.get("/people/{user_id}", response_class=HTMLResponse)
def person_page(request: Request, user_id: int, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        person = service.admin_get_user(db, user, user_id)
    except service.ServiceError:
        return HTMLResponse("Not found", status_code=404)
    for srv in person["server_list"]:
        srv["status_label"], srv["tone"] = STATUS_TONE.get(srv["status"], (srv["status"], "idle"))
    return templates.TemplateResponse(
        request,
        "person.html",
        {"user": user, "nav": "people", "p": person, "is_self": person["id"] == user.id, **_people_flash(request)},
    )


@router.post("/people/{user_id}")
def person_save(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    max_instances: str = Form(""),
    max_vcpus: str = Form(""),
    max_disk_gb: str = Form(""),
    max_invites: str = Form(""),
    is_admin: str = Form(""),
):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        service.admin_update_user(
            db,
            user,
            user_id,
            max_instances=max_instances or None,
            max_vcpus=max_vcpus or None,
            max_disk_gb=max_disk_gb or None,
            max_invites=max_invites or None,
            is_admin=is_admin == "on",
        )
    except service.ServiceError as e:
        if e.status == 404:
            return HTMLResponse("Not found", status_code=404)
        return RedirectResponse(f"/people/{user_id}?err={quote(e.message)}", status_code=303)
    return RedirectResponse(f"/people/{user_id}?ok=saved", status_code=303)


@router.post("/people/{user_id}/suspend")
def person_suspend(request: Request, user_id: int, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        service.admin_suspend_user(db, user, user_id)
    except service.ServiceError as e:
        if e.status == 404:
            return HTMLResponse("Not found", status_code=404)
        return RedirectResponse(f"/people/{user_id}?err={quote(e.message)}", status_code=303)
    return RedirectResponse(f"/people/{user_id}?ok=suspended", status_code=303)


@router.post("/people/{user_id}/unsuspend")
def person_unsuspend(request: Request, user_id: int, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        service.admin_unsuspend_user(db, user, user_id)
    except service.ServiceError as e:
        if e.status == 404:
            return HTMLResponse("Not found", status_code=404)
        return RedirectResponse(f"/people/{user_id}?err={quote(e.message)}", status_code=303)
    return RedirectResponse(f"/people/{user_id}?ok=unsuspended", status_code=303)


@router.post("/people/{user_id}/unlock")
def person_unlock(request: Request, user_id: int, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        service.admin_unlock_user(db, user, user_id)
    except service.ServiceError as e:
        if e.status == 404:
            return HTMLResponse("Not found", status_code=404)
        return RedirectResponse(f"/people/{user_id}?err={quote(e.message)}", status_code=303)
    return RedirectResponse(f"/people/{user_id}?ok=unlocked", status_code=303)


@router.post("/people/{user_id}/reset-2fa")
def person_reset_2fa(request: Request, user_id: int, db: Session = Depends(get_db)):
    user, resp = _admin_or_404(request, db)
    if resp:
        return resp
    try:
        service.admin_reset_2fa(db, user, user_id)
    except service.ServiceError as e:
        if e.status == 404:
            return HTMLResponse("Not found", status_code=404)
        return RedirectResponse(f"/people/{user_id}?err={quote(e.message)}", status_code=303)
    return RedirectResponse(f"/people/{user_id}?ok=2fa_reset", status_code=303)


# ---- admin: create invites ----
def _invite_url(inv: Invite) -> str:
    # always use the configured public URL, not however the admin reached the panel
    return f"{get_settings().PUBLIC_URL.rstrip('/')}/join/{inv.token}"


@router.get("/invites", response_class=HTMLResponse)
def invites_page(request: Request, db: Session = Depends(get_db), flash: str = ""):
    user, denied = _admin_or_404(request, db)
    if denied:
        return denied
    invites = db.scalars(select(Invite).order_by(Invite.id.desc()).limit(50)).all()
    rows = [
        {
            "id": inv.id,
            "note": inv.note or "—",
            "email": inv.email or "anyone",
            "has_email": inv.email is not None,
            "url": _invite_url(inv),
            "redeemed": inv.redeemed_by is not None,
        }
        for inv in invites
    ]
    pending = db.scalars(
        select(InviteRequest).where(InviteRequest.status == "pending").order_by(InviteRequest.id)
    ).all()
    return templates.TemplateResponse(
        request,
        "invites.html",
        {
            "user": user,
            "invites": rows,
            "requests": pending,
            "email_on": bool(get_settings().WARPYARD_RESEND_TOKEN),
            "flash": flash,
        },
    )


@router.post("/invites")
def invites_mint(
    request: Request,
    db: Session = Depends(get_db),
    note: str = Form(""),
    email: str = Form(""),
):
    user, denied = _admin_or_404(request, db)
    if denied:
        return denied
    inv = Invite(
        token=security.new_invite_token(),
        email=(email.strip().lower() or None),
        note=(note.strip()[:120] or None),
        created_by=user.id,
    )
    db.add(inv)
    db.commit()
    flash = ""
    if inv.email:  # pinned to an address → email the link straight away
        flash = "sent" if mailer.send_invite(inv.email, _invite_url(inv), inv.note) else "sendfail"
    return RedirectResponse(f"/invites?flash={flash}" if flash else "/invites", status_code=303)


@router.post("/invites/{invite_id}/send")
def invite_send(request: Request, invite_id: int, db: Session = Depends(get_db)):
    user, denied = _admin_or_404(request, db)
    if denied:
        return denied
    inv = db.get(Invite, invite_id)
    if not inv or not inv.email or inv.redeemed_by is not None:
        return RedirectResponse("/invites", status_code=303)
    ok = mailer.send_invite(inv.email, _invite_url(inv), inv.note)
    return RedirectResponse(f"/invites?flash={'sent' if ok else 'sendfail'}", status_code=303)
