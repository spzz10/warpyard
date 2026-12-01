"""CSRF protection for the session-authenticated surfaces (dashboard, console, OAuth consent).

Why it's needed: tenant sites are <label>.BASE_DOMAIN — SAME-SITE with the dashboard — so
SameSite=Lax on the session cookie gives no protection against a tenant page auto-submitting
POST /oauth/authorize, /servers/{id}/destroy, a backup restore, etc.

How: one random token per session (minted at login and on first form render), echoed back as
the `_csrf` form field or the `X-CSRF-Token` header (HTMX: `hx-headers` on <body>). Enforced
here, in one pure-ASGI middleware (BaseHTTPMiddleware would buffer the MCP SSE stream), for
every non-safe request that carries a session — bearer-authenticated surfaces (/api/v1, /mcp,
/oauth/token + /oauth/register, /edge) never have one and are skipped by path
too. A present Origin (else Referer) must also match our own host: belt-and-braces against a
leaked token. Sits INSIDE SessionMiddleware (added before it) so it can read scope["session"].
"""

import secrets
from urllib.parse import parse_qs, urlparse

from jinja2 import pass_context
from starlette.responses import JSONResponse, PlainTextResponse

from app.config import get_settings

SESSION_KEY = "_csrf"
FIELD = "_csrf"
HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# no session auth on these — they authenticate by bearer/shared secret (or not at all)
EXEMPT_PREFIXES = ("/api/", "/mcp", "/oauth/token", "/oauth/register", "/edge/", "/healthz")
_MAX_FORM_BYTES = 1 << 20  # forms here are small (the biggest is a 16 KiB cloud-config)


def get_token(session: dict) -> str:
    """The session's token, minted on first need."""
    tok = session.get(SESSION_KEY)
    if not tok:
        tok = session[SESSION_KEY] = secrets.token_urlsafe(32)
    return tok


@pass_context
def csrf_token(ctx) -> str:
    """Jinja global: `{{ csrf_token() }}` — install with `templates.env.globals["csrf_token"]`."""
    return get_token(ctx["request"].session)


def _origin_ok(headers: dict[bytes, bytes]) -> bool:
    """Origin (else Referer) must name our own host. Scheme is ignored: uvicorn isn't told to
    trust the edge's X-Forwarded-Proto, so request.url says http behind the https edge. The
    dashboard host is the Host header (Caddy passes it through) or PUBLIC_URL."""
    src = headers.get(b"origin") or headers.get(b"referer")
    if not src:
        return True  # nothing to check — the token is the primary defense
    got = (urlparse(src.decode("latin-1")).hostname or "").lower()
    if not got:
        return False  # "null" origin (sandboxed iframe, data: page) is never us
    own = {(urlparse(get_settings().PUBLIC_URL).hostname or "").lower()}
    for name in (b"x-forwarded-host", b"host"):
        raw = headers.get(name, b"").decode("latin-1").split(",")[0].strip().lower()
        if raw:
            own.add(raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw)
    return got in own


class CSRFProtect:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS or scope["path"].startswith(EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        session = scope.get("session") or {}
        expected = session.get(SESSION_KEY)
        if not session.get("uid") and not expected:
            # no session at all (a bare login/join/reset POST, an API client) — nothing to protect
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        ok = bool(expected) and _origin_ok(headers)
        if ok:
            supplied = headers.get(HEADER.encode(), b"").decode("latin-1")
            if not supplied:
                supplied, receive = await self._form_token(headers, receive)
            ok = bool(supplied) and secrets.compare_digest(supplied, expected)
        if not ok:
            await self._reject(headers)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    async def _form_token(headers, receive):
        """Pull `_csrf` out of a urlencoded form body, then hand the app a receive() that
        replays the body it just consumed."""
        ctype = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip().lower()
        if ctype != "application/x-www-form-urlencoded":
            return "", receive
        chunks, more, size = [], True, 0
        while more:
            msg = await receive()
            if msg["type"] != "http.request":
                return "", receive  # disconnected mid-body
            chunk = msg.get("body", b"")
            size += len(chunk)
            if size > _MAX_FORM_BYTES:
                return "", receive
            chunks.append(chunk)
            more = msg.get("more_body", False)
        body = b"".join(chunks)
        token = parse_qs(body.decode("latin-1"), keep_blank_values=True).get(FIELD, [""])[0]
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        return token, replay

    @staticmethod
    def _reject(headers):
        msg = "Form expired or came from another site — reload the page and try again."
        accept = headers.get(b"accept", b"").decode("latin-1")
        if "application/json" in accept:
            return JSONResponse({"error": "csrf", "detail": msg}, status_code=403)
        return PlainTextResponse(msg, status_code=403)
