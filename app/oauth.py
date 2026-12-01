"""OAuth 2.1 authorization server for the MCP server (and any OAuth client). Public clients
with PKCE + dynamic client registration. The AS lives on the control plane (PUBLIC_URL)
where user sessions already exist; the MCP resource server validates the tokens it issues."""

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import ratelimit
from app.config import get_settings
from app.database import get_db
from app.models import OAuthClient, OAuthCode, OAuthToken, User, touch_last_login
from app.templating import make_templates
from app.web import error_page

router = APIRouter(tags=["oauth"])
_BAD_CLIENT = (
    "The app that sent you here isn't registered, or its return address doesn't match. "
    "Start the connection again from the app."
)
templates = make_templates()

CODE_TTL = 300  # seconds
TOKEN_TTL = 30 * 24 * 3600  # 30 days
SCOPE = "servers"  # single scope: manage the user's servers


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
# schemes a registered redirect URI may never use: they run in or read from the browser
# instead of handing the code to an app
_BAD_SCHEMES = {"javascript", "data", "vbscript", "file", "blob", "about", "ws", "wss", "ftp", "view-source"}
MAX_REDIRECT_URIS = 10


def token_hash(token_str: str) -> str:
    """Access tokens are stored as their sha256 (like API keys): a DB or backup read yields
    nothing usable."""
    return hashlib.sha256(token_str.encode()).hexdigest()


def valid_redirect_uri(uri) -> bool:
    """https anywhere, plain http only to loopback (RFC 8252 native clients), or an app's own
    private scheme (cursor://, vscode://). Never a browser-executed scheme, a fragment, or
    whitespace/control characters."""
    if not isinstance(uri, str) or not (0 < len(uri) <= 1024):
        return False
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in uri):
        return False
    try:
        u = urlparse(uri)
        host = (u.hostname or "").lower()
    except ValueError:
        return False
    scheme = u.scheme.lower()
    if not scheme or u.fragment or scheme in _BAD_SCHEMES:
        return False
    if scheme == "https":
        return bool(host)
    if scheme == "http":
        return host in _LOOPBACK_HOSTS
    return "." in scheme or len(scheme) >= 4  # private-use scheme of a native app


def redirect_destination(uri: str) -> str:
    """Plain-language description of where an approval sends the user, for the consent page."""
    u = urlparse(uri)
    host = (u.hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return "an app on this computer"
    if u.scheme.lower() == "https":
        return host
    return f"the {u.scheme.lower()} app on this device"


def _issuer() -> str:
    return get_settings().PUBLIC_URL.rstrip("/")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# ── discovery metadata ─────────────────────────────────────────────────
@router.get("/.well-known/oauth-authorization-server")
def as_metadata():
    iss = _issuer()
    return JSONResponse(
        {
            "issuer": iss,
            "authorization_endpoint": f"{iss}/oauth/authorize",
            "token_endpoint": f"{iss}/oauth/token",
            "registration_endpoint": f"{iss}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [SCOPE],
        }
    )


@router.get("/.well-known/oauth-protected-resource")
def rs_metadata(request: Request):
    # the resource server is whatever host the client reached (e.g. the MCP_URL hostname)
    host = request.headers.get("host", request.url.netloc)
    return JSONResponse(
        {
            "resource": f"https://{host}",
            "authorization_servers": [_issuer()],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
        }
    )


# also expose the RS metadata under the /mcp path form some clients probe
@router.get("/.well-known/oauth-protected-resource/mcp")
def rs_metadata_mcp(request: Request):
    return rs_metadata(request)


# ── dynamic client registration (RFC 7591) ─────────────────────────────
@router.post("/oauth/register")
async def register(request: Request, db: Session = Depends(get_db)):
    # dynamic registration is unauthenticated by design (RFC 7591); throttle it so an
    # outsider can't spam OAuthClient rows into the DB
    if not ratelimit.allow("oauth_reg", ratelimit.client_key(request)):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    body = await request.json()
    redirect_uris = body.get("redirect_uris") or []
    if (
        not isinstance(redirect_uris, list)
        or not (0 < len(redirect_uris) <= MAX_REDIRECT_URIS)
        or not all(valid_redirect_uri(u) for u in redirect_uris)
    ):
        return JSONResponse(
            {
                "error": "invalid_redirect_uri",
                "error_description": "redirect_uris must be https, http on localhost, or an app scheme",
            },
            status_code=400,
        )
    name = body.get("client_name")
    client_id = "wyc_" + secrets.token_urlsafe(18)
    db.add(
        OAuthClient(
            client_id=client_id,
            client_name=(name if isinstance(name, str) else "").strip()[:128] or None,
            redirect_uris="\n".join(redirect_uris),
        )
    )
    db.commit()
    return JSONResponse(
        {
            "client_id": client_id,
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
        status_code=201,
    )


# ── authorization endpoint ─────────────────────────────────────────────
def _current_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    # a suspended account's session cookie is void everywhere, not just at the login form
    return user if user is not None and user.status == "active" else None


@router.get("/oauth/authorize")
def authorize(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == q.get("client_id", "")))
    redirect_uri = q.get("redirect_uri", "")
    if not client or redirect_uri not in client.redirect_uris.split("\n"):
        return error_page(request, 400, "Can't connect this app", _BAD_CLIENT)
    if not valid_redirect_uri(redirect_uri):  # a client registered before URIs were validated
        return error_page(request, 400, "Can't connect this app", _BAD_CLIENT)
    if q.get("response_type") != "code" or q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
        # an error page, not a redirect: anyone can register a client, so bouncing an
        # anonymous visitor to its redirect URI would make this an open redirector
        return error_page(
            request,
            400,
            "Can't connect this app",
            "The app sent an incomplete sign-in request. Start the connection again from the app.",
        )

    user = _current_user(request, db)
    if not user:
        # log in first, then come back to this exact authorize URL
        nxt = f"/oauth/authorize?{urlencode(dict(q))}"
        return RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)

    return templates.TemplateResponse(
        request,
        "consent.html",
        {
            "user": user,
            "client_name": client.client_name or "An application",
            "destination": redirect_destination(redirect_uri),
            "params": dict(q),
        },
    )


@router.post("/oauth/authorize")
def authorize_decision(
    request: Request,
    db: Session = Depends(get_db),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    code_challenge: str = Form(...),
    state: str = Form(""),
    scope: str = Form(""),
    decision: str = Form(...),
):
    user = _current_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=303)
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if not client or redirect_uri not in client.redirect_uris.split("\n") or not valid_redirect_uri(redirect_uri):
        return error_page(request, 400, "Can't connect this app", _BAD_CLIENT)
    if decision != "approve":
        return _deny_redirect(redirect_uri, state, "access_denied")
    code = secrets.token_urlsafe(32)
    db.add(
        OAuthCode(
            code=code,
            client_id=client_id,
            user_id=user.id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            scope=SCOPE,
            expires_at=datetime.now(UTC) + timedelta(seconds=CODE_TTL),
        )
    )
    db.commit()
    sep = "&" if "?" in redirect_uri else "?"
    callback = f"{redirect_uri}{sep}{urlencode({'code': code, 'state': state})}"
    if _is_loopback(redirect_uri):
        # Loopback clients (e.g. the Claude Code CLI) run a local listener that the browser
        # can only reach if it's on the same machine. Rather than dump the user on a browser
        # "can't connect to localhost" error, show a guidance page that copies the code and
        # also tries to hand it off in the background (seamless when it IS the same machine).
        return templates.TemplateResponse(
            request,
            "oauth_complete.html",
            {
                "callback_url": callback,
                "code": code,
                "minutes": CODE_TTL // 60,
            },
        )
    return RedirectResponse(callback, status_code=303)


def _is_loopback(redirect_uri: str) -> bool:
    u = urlparse(redirect_uri)
    return u.scheme.lower() == "http" and (u.hostname or "").lower() in _LOOPBACK_HOSTS


def _deny_redirect(redirect_uri: str, state: str | None, error: str):
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(f"{redirect_uri}{sep}{urlencode({'error': error, 'state': state or ''})}", status_code=303)


# ── token endpoint ─────────────────────────────────────────────────────
@router.post("/oauth/token")
def token(
    db: Session = Depends(get_db),
    grant_type: str = Form(...),
    code: str = Form(...),
    code_verifier: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(""),
):
    if grant_type != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    row = db.scalar(select(OAuthCode).where(OAuthCode.code == code))
    if not row or row.used or row.client_id != client_id or row.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    # OAuth 2.1 makes redirect_uri optional here (PKCE binds the exchange); when a client
    # does send it, it must be the one the code was issued to
    if redirect_uri and redirect_uri != row.redirect_uri:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    # PKCE: base64url(sha256(verifier)) must equal the stored challenge
    if not hmac.compare_digest(_b64(hashlib.sha256(code_verifier.encode()).digest()), row.code_challenge):
        return JSONResponse({"error": "invalid_grant", "error_description": "PKCE failed"}, status_code=400)
    row.used = True
    now = datetime.now(UTC)
    # housekeeping: expired tokens and spent/expired codes are dead weight
    no_sync = {"synchronize_session": False}  # set-based deletes; nothing loaded depends on them
    db.execute(delete(OAuthToken).where(OAuthToken.expires_at < now), execution_options=no_sync)
    db.execute(delete(OAuthCode).where(OAuthCode.expires_at < now - timedelta(days=1)), execution_options=no_sync)
    access = "wyt_" + secrets.token_urlsafe(32)
    db.add(
        OAuthToken(
            token=token_hash(access),
            client_id=client_id,
            user_id=row.user_id,
            scope=row.scope,
            expires_at=datetime.now(UTC) + timedelta(seconds=TOKEN_TTL),
        )
    )
    db.commit()
    return JSONResponse(
        {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": TOKEN_TTL,
            "scope": row.scope,
        }
    )


def user_for_token(db: Session, token_str: str) -> User | None:
    """Used by the MCP resource server to validate a Bearer token."""
    row = db.scalar(select(OAuthToken).where(OAuthToken.token == token_hash(token_str)))
    if not row:
        return None
    if row.expires_at and row.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        return None
    if row.user.status != "active":
        return None
    if touch_last_login(row.user):
        db.commit()
    return row.user


def revoke_user_tokens(db: Session, user_id: int) -> int:
    """Drop every access token of an account (password change/reset, admin action). The
    caller commits."""
    res = db.execute(
        delete(OAuthToken).where(OAuthToken.user_id == user_id), execution_options={"synchronize_session": False}
    )
    return res.rowcount or 0


def connected_apps(db: Session, user: User) -> list[dict]:
    """The account's live access tokens, newest first, for the Connected apps list."""
    now = datetime.now(UTC)
    rows = db.execute(
        select(OAuthToken, OAuthClient)
        .outerjoin(OAuthClient, OAuthClient.client_id == OAuthToken.client_id)
        .where(OAuthToken.user_id == user.id)
        .order_by(OAuthToken.id.desc())
    ).all()
    out = []
    for tok, client in rows:
        if tok.expires_at and tok.expires_at.replace(tzinfo=UTC) < now:
            continue
        first_uri = (client.redirect_uris.split("\n")[0] if client else "") or ""
        out.append(
            {
                "id": tok.id,
                "name": (client.client_name if client else None) or "An application",
                "destination": redirect_destination(first_uri) if first_uri else "",
                "created_at": tok.created_at,
                "expires_at": tok.expires_at,
            }
        )
    return out


def revoke_app(db: Session, user: User, token_id: int) -> bool:
    row = db.get(OAuthToken, token_id)
    if not row or row.user_id != user.id:
        return False
    db.delete(row)
    db.commit()
    return True
