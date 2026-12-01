"""Design gallery and mock pages (dev only; design/DESIGN-SYSTEM.md sections 7 and 8).

    GET /_design               every primitive in every state      (design/gallery.html)
    GET /_design/mock/servers  a servers list built from macros     (design/mock_servers.html)
    GET /_design/mock/server   a server detail page, same           (design/mock_server.html)

Every handler 404s unless DESIGN_GALLERY=1 (app/config.py), so the routes do not exist in
production. No auth: nothing here reads the database or a session. The data is static and
mirrors the nine seed servers of design/tools/preview_host.py, so the mocks show every
status the product renders. All three templates get the same context:

    servers  MOCK_SERVERS, nine dicts: label, hostname, status, plan (name) and plan_slug,
             image (name) and image_slug, virt (qemu or lxc), vmid, ipv4, ssh_port,
             created_at (ISO 8601, UTC), type (server, container, app or game), error
    server   MOCK_SERVER, web-1 plus the detail-page extras: vcpus, memory_mb, disk_gb, tls,
             backups, last_backup_at, domains, ports, snapshots, snapshot_count,
             backup_count, transfer (in_gb, out_gb, limit_gb), a metrics placeholder and
             activity (recent events, newest first)
    nav      the provisional shell's nav groups (contract section 4, "Shell"); preview_nav is
             the gallery's variant with the nine servers as items
    icons    every <symbol id> in app/static/icons.svg, sorted
    palette  the colour tokens of app/static/css/tokens.css resolved to hex for both themes
             (scales, semantic list) and the contrast ratios of the pairs design/TOKENS.md
             requires, computed from those values, not copied
    ago, when
             relative ("20 days ago") and absolute ("2026-09-10 12:00 UTC") text for an ISO
             timestamp, measured from the frozen _NOW so screenshots stay stable
"""

import re
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.config import get_settings
from app.templating import STATIC_DIR, make_templates

router = APIRouter(tags=["design"])
templates = make_templates()

# A frozen "now" so the mock pages render the same dates on every run (screenshots diff clean).
_NOW = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
_PLANS = {"wy-1-1": "Warpyard 1GB", "wy-2-2": "Warpyard 2GB", "wy-2-4": "Warpyard 4GB", "wy-4-8": "Warpyard 8GB"}
_IMAGES = {
    "ubuntu-24.04": "Ubuntu 24.04 LTS",
    "debian-12": "Debian 12",
    "ubuntu-24.04-ct": "Ubuntu 24.04 (Container)",
    "web-2404": "Push-to-deploy (Caddy + Node)",
    "wordpress": "WordPress",
    "minecraft": "Minecraft (LinuxGSM)",
}


def _iso(days: int = 0, minutes: int = 0) -> str:
    return (_NOW - timedelta(days=days, minutes=minutes)).isoformat()


def _server(
    n: int,
    label: str,
    image: str,
    plan: str,
    status: str,
    kind: str,
    vmid: int | None = None,
    ip: int | None = None,
    age_days: int = 0,
    virt: str = "qemu",
    error: str | None = None,
) -> dict:
    """One list row, shaped like the seed's Instance plus what the list page shows. `n` is the
    seed's database id: the SSH forward on the edge is SSH_FORWARD_BASE + id."""
    s = get_settings()
    return {
        "id": n,
        "label": label,
        "hostname": f"{label}.{s.BASE_DOMAIN}" if vmid else None,
        "status": status,
        "plan": _PLANS[plan],
        "plan_slug": plan,
        "image": _IMAGES[image],
        "image_slug": image,
        "virt": virt,
        "vmid": vmid,
        "ipv4": f"10.66.0.{ip}" if ip else None,
        "ssh_port": s.SSH_FORWARD_BASE + n if vmid else None,
        "created_at": _iso(days=age_days) if age_days else _iso(minutes=2),
        "type": kind,
        "error": error,
    }


MOCK_SERVERS = [
    _server(1, "web-1", "ubuntu-24.04", "wy-2-2", "running", "server", vmid=90001, ip=101, age_days=20),
    _server(2, "api-staging", "debian-12", "wy-1-1", "stopped", "server", vmid=90002, ip=102, age_days=45),
    _server(3, "build-box", "ubuntu-24.04", "wy-4-8", "booting", "server", vmid=90003, ip=103),
    _server(4, "new-server", "wordpress", "wy-2-4", "provisioning", "app"),
    _server(
        5,
        "broken-vm",
        "debian-12",
        "wy-1-1",
        "error",
        "server",
        vmid=90005,
        ip=105,
        age_days=1,
        error="Clone failed: storage 'vmpool-enc' is full (needs 20 GiB, 4.1 GiB free)",
    ),
    _server(6, "nightly-jobs", "ubuntu-24.04", "wy-1-1", "sleeping", "server", vmid=90006, ip=106, age_days=60),
    _server(
        7, "bot-ct", "ubuntu-24.04-ct", "wy-1-1", "running", "container", vmid=90007, ip=107, age_days=12, virt="lxc"
    ),
    _server(8, "mc-survival", "minecraft", "wy-2-4", "running", "game", vmid=90008, ip=108, age_days=10),
    _server(9, "shop", "web-2404", "wy-2-2", "running", "app", vmid=90009, ip=109, age_days=30),
]

MOCK_SERVER = {
    **MOCK_SERVERS[0],
    "vcpus": 2,
    "memory_mb": 2048,
    "disk_gb": 40,
    "tls": True,
    "backups": True,
    "last_backup_at": _iso(minutes=16 * 60),
    "domains": [
        {"hostname": MOCK_SERVERS[0]["hostname"], "kind": "platform", "status": "active"},
        {"hostname": "blog.example.com", "kind": "custom", "status": "active"},
        {"hostname": "www.example.org", "kind": "custom", "status": "pending"},
    ],
    "ports": [
        {"protocol": "tcp", "public_port": MOCK_SERVERS[0]["ssh_port"], "target_port": 22, "source": "ssh"},
        {
            "protocol": "tcp",
            "public_port": get_settings().USER_FORWARD_BASE + 1 * 4,
            "target_port": 8080,
            "source": "user",
        },
    ],
    "snapshots": [
        {"name": "before-upgrade", "description": "via Warpyard", "created_at": _iso(days=2)},
        {"name": "wy-auto-resize-20260921-0312", "description": "auto: before resize", "created_at": _iso(days=8)},
    ],
    "snapshot_count": 2,
    "backup_count": 7,
    "transfer": {"in_gb": 140, "out_gb": 72, "limit_gb": 1000},
    # placeholder until Phase 3 points wycharts.js at the real metrics endpoint
    "metrics": {"cpu_pct": 12, "memory_pct": 43, "disk_pct": 31, "series": []},
    # newest first, the way the Activity tab lists them
    "activity": [
        {"at": _iso(minutes=16 * 60), "event": "Backup completed", "detail": "Nightly backup, 8.2 GB, 4 min"},
        {"at": _iso(days=2), "event": "Snapshot taken", "detail": "before-upgrade"},
        {"at": _iso(days=5), "event": "Rebooted", "detail": "Requested from the dashboard"},
        {"at": _iso(days=8), "event": "Resized", "detail": "Warpyard 1GB to Warpyard 2GB"},
        {"at": _iso(days=18), "event": "Domain added", "detail": "blog.example.com"},
        {"at": _iso(days=20), "event": "Created", "detail": "Ubuntu 24.04 LTS on Warpyard 1GB"},
    ],
}

# The console nav as components/shell.html defines it (nav_main + nav_admin), with Servers pointing
# at the mock list so the two mock pages link to each other.
NAV = [
    {
        "label": None,
        "items": [
            {"id": "servers", "label": "Servers", "href": "/_design/mock/servers", "icon": "server"},
            {"id": "account", "label": "Account", "href": "/account", "icon": "user"},
            {"id": "docs", "label": "Docs", "href": "/docs", "icon": "book-open"},
            {"id": "handbook", "label": "Handbook", "href": "/docs/platform", "icon": "file-text"},
        ],
    },
    {
        "label": "Admin",
        "items": [
            {"id": "host", "label": "Host", "href": "/host", "icon": "cpu"},
            {"id": "people", "label": "Members", "href": "/people", "icon": "users"},
            {"id": "invites", "label": "Invites", "href": "/invites", "icon": "mail"},
        ],
    },
]


_TYPE_ICON = {"server": "server", "container": "container", "app": "box", "game": "zap"}


def _preview_nav() -> list[dict]:
    """The gallery's shell preview: the top nav group plus the nine mock servers as nav items."""
    items = [
        {"id": s["label"], "label": s["label"], "href": "/_design/mock/server", "icon": _TYPE_ICON[s["type"]]}
        for s in MOCK_SERVERS
    ]
    return [NAV[0], {"label": "Servers", "items": items}]


def ago(iso: str | None) -> str:
    """'20 days ago' for an ISO timestamp, measured from the frozen _NOW."""
    if not iso:
        return ""
    seconds = int((_NOW - datetime.fromisoformat(iso)).total_seconds())
    if seconds < 60:
        return "just now"
    for unit, size, limit in (("minute", 60, 3600), ("hour", 3600, 86400), ("day", 86400, 30 * 86400)):
        if seconds < limit:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    n = seconds // (30 * 86400)
    return f"{n} month{'' if n == 1 else 's'} ago"


def when(iso: str | None) -> str:
    """'2026-09-10 12:00 UTC' for an ISO timestamp (the title text behind a relative time)."""
    return datetime.fromisoformat(iso).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if iso else ""


# ── tokens and contrast (gallery section 1) ─────────────────────────────────

_DECL = re.compile(r"(--wy-[a-z0-9-]+)\s*:\s*([^;]+);")
_VAR = re.compile(r"var\((--wy-[a-z0-9-]+)\)")
_HEX = re.compile(r"^#[0-9a-f]{6}$")
_SCALE = re.compile(r"^--wy-(neutral|accent)-\d+$")

# design/TOKENS.md, "Contrast: required pairs" (foreground, background, minimum ratio) plus the
# text/muted/accent-on-every-surface pairs contract section 8 asks the gallery to show.
CONTRAST_PAIRS: tuple[tuple[str, str, float], ...] = (
    ("--wy-text", "--wy-bg", 4.5),
    ("--wy-text", "--wy-surface", 4.5),
    ("--wy-text", "--wy-surface-raised", 4.5),
    ("--wy-text", "--wy-surface-sunken", 4.5),
    ("--wy-text", "--wy-accent-subtle", 4.5),
    ("--wy-text-muted", "--wy-bg", 4.5),
    ("--wy-text-muted", "--wy-surface", 4.5),
    ("--wy-text-muted", "--wy-surface-raised", 4.5),
    ("--wy-text-muted", "--wy-surface-sunken", 4.5),
    ("--wy-text-muted", "--wy-accent-subtle", 4.5),
    ("--wy-accent", "--wy-bg", 4.5),
    ("--wy-accent", "--wy-surface", 4.5),
    ("--wy-accent", "--wy-surface-raised", 4.5),
    ("--wy-accent", "--wy-surface-sunken", 4.5),
    ("--wy-accent", "--wy-accent-subtle", 4.5),
    ("--wy-text-on-accent", "--wy-accent", 4.5),
    ("--wy-text-on-accent", "--wy-accent-hover", 4.5),
    ("--wy-success-fg", "--wy-success-bg", 4.5),
    ("--wy-success-fg", "--wy-surface", 4.5),
    ("--wy-warning-fg", "--wy-warning-bg", 4.5),
    ("--wy-warning-fg", "--wy-surface", 4.5),
    ("--wy-danger-fg", "--wy-danger-bg", 4.5),
    ("--wy-danger-fg", "--wy-surface", 4.5),
    ("--wy-info-fg", "--wy-info-bg", 4.5),
    ("--wy-info-fg", "--wy-surface", 4.5),
    ("--wy-neutral-fg", "--wy-neutral-bg", 4.5),
    ("--wy-neutral-0", "--wy-danger", 4.5),
    ("--wy-neutral-0", "--wy-danger-hover", 4.5),
    ("--wy-border-control", "--wy-surface", 3.0),
    ("--wy-focus", "--wy-bg", 3.0),
    ("--wy-focus", "--wy-surface", 3.0),
    ("--wy-chart-1", "--wy-surface", 3.0),
    ("--wy-chart-2", "--wy-surface", 3.0),
)


def _block(css: str, prelude: str) -> str:
    """The declarations inside the first `prelude {` block of a stylesheet ('' when absent)."""
    start = css.find(prelude + " {")
    if start < 0:
        return ""
    body_start = css.index("{", start) + 1
    return css[body_start : css.index("}", body_start)]


def _resolve(values: dict[str, str]) -> dict[str, str]:
    """Follow var(--wy-x) references until every value is a literal."""
    out = dict(values)
    for _ in range(8):  # the deepest chain in tokens.css is two hops
        changed = False
        for name, value in out.items():
            new = _VAR.sub(lambda m: out.get(m.group(1), m.group(0)), value)
            if new != value:
                out[name], changed = new, True
        if not changed:
            break
    return out


def _luminance(hex_colour: str) -> float:
    def lin(c: int) -> float:
        v = c / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(fg: str, bg: str) -> float:
    """WCAG 2.x contrast ratio of two #rrggbb colours."""
    a, b = _luminance(fg), _luminance(bg)
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


@lru_cache
def palette() -> dict:
    """tokens.css read once per process: every colour token resolved to hex (the product has one,
    dark, theme on :root), plus the contrast of every pair in CONTRAST_PAIRS."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC_DIR / "css" / "tokens.css").read_text(), flags=re.S)
    values = _resolve(dict(_DECL.findall(_block(css, ":root"))))
    colours = [n for n, v in values.items() if _HEX.match(v.strip())]
    scales = {
        group: [{"name": n, "value": values[n]} for n in colours if n.startswith(f"--wy-{group}-") and _SCALE.match(n)]
        for group in ("neutral", "accent")
    }
    semantic = [{"name": n, "value": values[n]} for n in colours if not _SCALE.match(n)]
    pairs = []
    for fg, bg, minimum in CONTRAST_PAIRS:
        ratio = contrast(values[fg], values[bg])
        pairs.append(
            {
                "fg": fg,
                "bg": bg,
                "min": minimum,
                "fg_hex": values[fg],
                "bg_hex": values[bg],
                "ratio": ratio,
                "ok": ratio >= minimum,
            }
        )
    return {"scales": scales, "semantic": semantic, "pairs": pairs, "all_ok": all(p["ok"] for p in pairs)}


@lru_cache
def icons() -> list[str]:
    """Every symbol id in the sprite, sorted (the gallery shows them all with their names)."""
    return sorted(set(re.findall(r'<symbol\b[^>]*\bid="([^"]+)"', (STATIC_DIR / "icons.svg").read_text())))


def _context() -> dict:
    return {
        "servers": MOCK_SERVERS,
        "server": MOCK_SERVER,
        "nav": NAV,
        "preview_nav": _preview_nav(),
        "icons": icons(),
        "palette": palette(),
        "ago": ago,
        "when": when,
    }


def _require_flag() -> None:
    # the branded 404 (app/main.py BrandedNotFound) is what a browser sees, same as any unknown path
    if not get_settings().DESIGN_GALLERY:
        raise HTTPException(404)


@router.get("/_design", response_class=HTMLResponse, include_in_schema=False)
def gallery(request: Request):
    _require_flag()
    return templates.TemplateResponse(request, "design/gallery.html", _context())


@router.get("/_design/mock/servers", response_class=HTMLResponse, include_in_schema=False)
def mock_servers(request: Request):
    _require_flag()
    return templates.TemplateResponse(request, "design/mock_servers.html", _context())


@router.get("/_design/mock/server", response_class=HTMLResponse, include_in_schema=False)
def mock_server(request: Request):
    _require_flag()
    return templates.TemplateResponse(request, "design/mock_server.html", _context())
