"""One Jinja environment for every server-rendered page.

app/web.py, app/console.py and app/oauth.py used to build their own Jinja2Templates and
hand-sync the same globals; make_templates() is the single place those globals come from.
It is also home to asset(), the cache-busting URL helper the design system's stylesheets and
script are loaded through (design/DESIGN-SYSTEM.md section 7).
"""

import hashlib
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from fastapi.templating import Jinja2Templates

from app import csrf, maintenance, settings_store
from app.config import get_settings

TEMPLATES_DIR = "app/templates"  # relative to the CWD, as before (the service runs from the repo root)
STATIC_DIR = Path(__file__).parent / "static"


@lru_cache
def asset(path: str) -> str:
    """`/static/<path>?v=<hash>`: the first 10 hex of the file's sha256, so a changed file gets a
    new URL past the edge's one-day cache for /static/*. Cached per process (a deploy restarts
    the service). A path that does not exist raises FileNotFoundError at first use, so a typo
    in a template fails the first render, and therefore a test, instead of 404ing quietly."""
    digest = hashlib.sha256((STATIC_DIR / path).read_bytes()).hexdigest()[:10]
    return f"/static/{path}?v={digest}"


def now() -> datetime:
    """Current UTC time, for relative-time rendering ("3 hours ago") in templates."""
    return datetime.now(UTC)


def make_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    settings = get_settings()
    # every template can reference deployment identity (domains, URLs) without each
    # route having to thread it through its context
    templates.env.globals["settings"] = settings
    templates.env.globals["contact_email"] = settings.CONTACT_EMAIL
    templates.env.globals["csrf_token"] = csrf.csrf_token
    # admin-flipped platform switches (maintenance banner) — cached, so cheap on every render
    templates.env.globals["platform_setting"] = settings_store.get
    templates.env.globals["maintenance_banner"] = maintenance.banner
    templates.env.globals["status_url"] = settings.status_url
    templates.env.globals["asset"] = asset
    templates.env.globals["design_gallery"] = bool(settings.DESIGN_GALLERY)
    templates.env.globals["now"] = now
    templates.env.globals["csp_nonce"] = csp_nonce
    return templates


def csp_nonce(request) -> str:
    """The per-request CSP nonce app.main.SecurityHeaders put in the ASGI scope; every inline
    <script> carries it (the policy allows no other inline script)."""
    state = request.scope.get("state") or {}
    return state.get("csp_nonce", "")
