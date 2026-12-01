"""Edge sync API — the edge box's Caddy agent pulls its routing table from here.

Pull model (edge never needs inbound from the control plane): the edge agent polls
GET /edge/routes with a shared bearer token, renders Caddy snippets + the on-demand
authorizer allowlist, and reloads Caddy only when the content hash changes.

HTTP routes come from `http_routes`; raw TCP/UDP forwards from `edge_mappings`
(applied by the agent via a layer4 config — HTTP is what ships first).
"""

import hmac
import html

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import autosleep, ratelimit, service, states, statuspage
from app.config import get_settings
from app.database import get_db
from app.models import EdgeMapping, HttpRoute, Instance, StaticSite, Tunnel

router = APIRouter(prefix="/edge", tags=["edge"])


def _auth(authorization: str = Header(None)):
    token = get_settings().EDGE_SYNC_TOKEN
    if not token or not hmac.compare_digest(authorization or "", f"Bearer {token}"):
        raise HTTPException(401, "bad edge sync token")


@router.get("/routes", dependencies=[Depends(_auth)])
def routes(db: Session = Depends(get_db)):
    """Current desired edge state. Only routes for live instances with an assigned IP."""
    http_rows = db.execute(
        select(HttpRoute, Instance)
        .join(Instance, HttpRoute.instance_id == Instance.id)
        .where(Instance.status.notin_(states.TERMINAL_STATES), HttpRoute.status == "active")
    ).all()
    http = []
    for route, instance in http_rows:
        if instance.ip is None:
            continue
        # passthrough = the VM terminates its own TLS: the edge SNI-passes :443 straight to the
        # VM (never decrypts) and redirects :80→https. Otherwise the edge terminates and proxies
        # to the VM's :80 (legacy behaviour). One flag drives the agent's layer4 vs http rendering.
        # A gated instance MUST be edge-terminated (the edge has to see the request to forward-auth
        # it), so `gated` overrides passthrough while on.
        http.append(
            {
                "hostname": route.hostname,
                "upstream": f"{instance.ip.address}:{route.target_port}",
                "passthrough": bool(instance.tls_passthrough) and not instance.gated,
                "gated": bool(instance.gated),
                "https_upstream": f"{instance.ip.address}:443",
                # the VM's Caddy accepts a PROXY v2 header from the edge: the agent adds
                # `proxy_protocol v2` to this host's passthrough route (real client IPs)
                "proxy_protocol": bool(instance.proxy_protocol),
                # push-to-deploy hosts get branch previews (<slug>--<host>): the agent
                # renders one pattern snippet per host, no per-branch state. Owner-toggled
                # (auto-on for deploy-image servers); system route only — previews don't
                # apply to custom domains.
                "previews": route.kind == "system" and instance.previews_enabled,
                # auto-sleep: the VM is off (or still booting after a wake). The agent renders
                # these hosts as a "waking up" page proxied to /edge/wake instead of the VM;
                # the flag drops on the poll after the server is running again.
                "sleeping": instance.status == states.SLEEPING or autosleep.waking(instance),
            }
        )

    tcp_rows = db.execute(
        select(EdgeMapping, Instance)
        .join(Instance, EdgeMapping.instance_id == Instance.id)
        .where(Instance.status.notin_(states.TERMINAL_STATES))
    ).all()
    l4 = [
        {
            "protocol": m.protocol,
            "public_port": m.public_port,
            "upstream": f"{instance.ip.address}:{m.target_port}",
            # cloud firewall: source CIDRs allowed to reach this port ([] = anyone)
            "allow": service.allow_list(m),
        }
        for m, instance in tcp_rows
        if instance.ip is not None
    ]
    # tunnels: an ordinary edge-terminated route whose upstream is the gateway's loopback
    # listener for that tunnel; the gateway reads the `tunnels` list to know what to listen on
    s = get_settings()
    tunnels = []
    if s.GATEWAY_ENABLED:
        for t in db.scalars(select(Tunnel).order_by(Tunnel.id)).all():
            hostname = f"{t.name}.{s.BASE_DOMAIN}"
            tunnels.append({"name": t.name, "hostname": hostname, "port": t.port})
            http.append(
                {
                    "hostname": hostname,
                    "upstream": f"127.0.0.1:{t.port}",
                    "passthrough": False,
                    "gated": False,
                    "https_upstream": f"127.0.0.1:{t.port}",
                    "proxy_protocol": False,
                    "previews": False,
                    "sleeping": False,
                }
            )
    # static sites: the agent downloads each bundle once per version (sha256) from
    # /edge/sites/<name>.zip, unpacks it on its own disk and serves it with file_server
    static = []
    if s.SITES_ENABLED:
        for name, sha in db.execute(select(StaticSite.name, StaticSite.sha256).order_by(StaticSite.name)).all():
            static.append({"name": name, "hostname": f"{name}.{s.BASE_DOMAIN}", "sha256": sha})
    return {"http": http, "l4": l4, "tunnels": tunnels, "sites": static, "status": statuspage.payload(db)}


@router.get("/sites/{name}.zip", dependencies=[Depends(_auth)])
def site_bundle(name: str, db: Session = Depends(get_db)):
    """One static site's packed bundle, for the edge agent."""
    site = db.scalar(select(StaticSite).where(StaticSite.name == name.lower()))
    if site is None or site.blob is None:
        raise HTTPException(404, "no such site")
    return Response(site.blob.data, media_type="application/zip", headers={"X-Wy-Sha256": site.sha256})


class SshAuthBody(BaseModel):
    public_key: str = Field(max_length=8192)


@router.post("/ssh-auth", dependencies=[Depends(_auth)])
def ssh_auth(body: SshAuthBody, db: Session = Depends(get_db)):
    """The SSH gateway asks, per connection: whose key is this, and what may they reach?
    (service.gateway_grant). Edge-token only, like the route table."""
    return service.gateway_grant(db, body.public_key)


# ── wake-on-visit ────────────────────────────────────────────────────────────────
# Public by design (a sleeping host's snippet proxies every visitor here), so it takes no
# token: the only input is a hostname, the only effect is "wake the sleeping server that
# owns it", it is idempotent while waking, and it is throttled per client. The app vhost
# blocks /edge* (like /edge/gate), so it is reachable only through a tenant host's snippet.

_WAKE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
{refresh}<title>{title}</title>
<style>
/* wy:tokens */
/* generated by scripts/sync_inline_css.py from app/static/css/tokens.css: edit that file, then run the script */
:root{{--wy-neutral-0:#ffffff;--wy-neutral-50:#f7f8fa;--wy-neutral-100:#eff1f4;--wy-neutral-200:#e2e5ea;--wy-neutral-300:#cbd0d8;--wy-neutral-400:#9aa3b0;--wy-neutral-500:#6b7583;--wy-neutral-600:#525b68;--wy-neutral-700:#353a47;--wy-neutral-800:#1f222b;--wy-neutral-900:#13151b;--wy-neutral-950:#0a0b0f;--wy-accent-50:#f0efff;--wy-accent-100:#e3e1ff;--wy-accent-200:#cbc8ff;--wy-accent-300:#b1adff;--wy-accent-400:#918cff;--wy-accent-500:#7268f5;--wy-accent-600:#5b50e0;--wy-accent-700:#4a41bd;--wy-accent-800:#393294;--wy-accent-900:#272365;--wy-color-scheme:dark;--wy-bg:var(--wy-neutral-950);--wy-surface:var(--wy-neutral-900);--wy-surface-raised:var(--wy-neutral-800);--wy-surface-sunken:var(--wy-neutral-950);--wy-border:var(--wy-neutral-800);--wy-border-strong:var(--wy-neutral-700);--wy-border-control:var(--wy-neutral-500);--wy-text:var(--wy-neutral-50);--wy-text-muted:var(--wy-neutral-400);--wy-text-disabled:var(--wy-neutral-600);--wy-text-on-accent:var(--wy-neutral-900);--wy-accent:var(--wy-accent-400);--wy-accent-hover:var(--wy-accent-300);--wy-accent-subtle:#1d1b3c;--wy-accent-border:var(--wy-accent-500);--wy-focus:var(--wy-accent-400);--wy-success-bg:#12301f;--wy-success-fg:#3ecf8e;--wy-success-border:#1f5a39;--wy-warning-bg:#33270c;--wy-warning-fg:#e2b04a;--wy-warning-border:#6a5220;--wy-danger-bg:#3a1717;--wy-danger-fg:#f4736e;--wy-danger-border:#7a2b2b;--wy-info-bg:#1d1b3c;--wy-info-fg:var(--wy-accent-300);--wy-info-border:var(--wy-accent-800);--wy-neutral-bg:var(--wy-neutral-800);--wy-neutral-fg:var(--wy-neutral-300);--wy-neutral-border:var(--wy-neutral-700);--wy-danger:#db332f;--wy-danger-hover:#b72320;--wy-chart-1:var(--wy-accent-400);--wy-chart-2:var(--wy-neutral-400);--wy-chart-grid:var(--wy-neutral-800);--wy-kind:var(--wy-accent-400);--wy-kind-server:var(--wy-accent-400);--wy-kind-container:#4cc9f0;--wy-kind-app:#f472b6;--wy-kind-game:#fb923c;--wy-kind-site:#2dd4bf;--wy-shadow:0 8px 24px -4px rgb(0 0 0 / 0.6),0 0 0 1px var(--wy-border);--wy-overlay:rgb(0 0 0 / 0.6);--wy-font-sans:"Inter Variable",Inter,ui-sans-serif,system-ui,sans-serif;--wy-font-mono:"JetBrains Mono Variable","JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;--wy-text-xs:0.75rem;--wy-text-sm:0.8125rem;--wy-text-md:0.875rem;--wy-text-lg:1rem;--wy-text-xl:1.25rem;--wy-text-2xl:1.5rem;--wy-text-3xl:2rem;--wy-leading-tight:1.25;--wy-leading:1.5;--wy-weight-normal:400;--wy-weight-medium:500;--wy-weight-semibold:600;--wy-space-1:4px;--wy-space-2:8px;--wy-space-3:12px;--wy-space-4:16px;--wy-space-6:24px;--wy-space-8:32px;--wy-space-12:48px;--wy-space-16:64px;--wy-radius-sm:6px;--wy-radius-md:8px;--wy-radius-lg:12px;--wy-radius-pill:999px;--wy-content-max:1280px;--wy-sidebar:240px;--wy-sidebar-rail:56px;--wy-topbar:48px;--wy-motion-fast:120ms;--wy-motion:180ms;--wy-ease:cubic-bezier(0.2,0,0,1)}}
@media (prefers-reduced-motion:reduce){{:root{{--wy-motion-fast:0ms;--wy-motion:0ms}}}}
body.wy-root{{display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:var(--wy-space-6) var(--wy-space-4);background:var(--wy-bg);color:var(--wy-text);font-family:var(--wy-font-sans);font-size:var(--wy-text-md);font-weight:var(--wy-weight-normal);line-height:var(--wy-leading);color-scheme:var(--wy-color-scheme);-webkit-font-smoothing:antialiased}}
.wy-root *,.wy-root *::before,.wy-root *::after{{box-sizing:border-box}}
.wy-root a{{color:var(--wy-accent);text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:2px}}
.wy-root a:hover{{color:var(--wy-accent-hover)}}
.wy-root a:focus-visible,.wy-root .wy-btn:focus-visible{{outline:2px solid var(--wy-focus);outline-offset:2px;border-radius:var(--wy-radius-sm)}}
.wy-page{{display:flex;flex-direction:column;gap:var(--wy-space-4);width:100%;max-width:calc(var(--wy-space-16) * 7.5)}}
.wy-page--wide{{max-width:calc(var(--wy-space-16) * 9)}}
.wy-page > p{{margin:0}}
.wy-root .wy-logo{{display:inline-flex;align-items:center;gap:var(--wy-space-2);color:var(--wy-text);font-size:var(--wy-text-md);font-weight:var(--wy-weight-semibold);line-height:var(--wy-leading-tight);text-decoration:none;white-space:nowrap}}
.wy-root .wy-logo:hover{{color:var(--wy-text)}}
.wy-logo__mark{{flex:none}}
.wy-card{{padding:var(--wy-space-6);border:1px solid var(--wy-border);border-radius:var(--wy-radius-lg);background:var(--wy-surface)}}
.wy-card > :first-child{{margin-top:0}}
.wy-card > :last-child{{margin-bottom:0}}
.wy-card__title{{margin:0 0 var(--wy-space-2);color:var(--wy-text);font-size:var(--wy-text-xl);font-weight:var(--wy-weight-semibold);line-height:var(--wy-leading-tight);overflow-wrap:anywhere}}
.wy-card p{{margin:0 0 var(--wy-space-4);color:var(--wy-text-muted)}}
.wy-card b{{color:var(--wy-text);font-weight:var(--wy-weight-semibold)}}
.wy-card code{{color:var(--wy-text);font-family:var(--wy-font-mono);font-size:var(--wy-text-sm);overflow-wrap:anywhere}}
.wy-badge{{display:inline-flex;align-items:center;gap:calc(var(--wy-space-1) * 1.5);min-height:calc(var(--wy-space-4) + var(--wy-space-1));margin:0 0 var(--wy-space-3);padding:0 var(--wy-space-2);border:1px solid var(--wy-neutral-border);border-radius:var(--wy-radius-pill);background:var(--wy-neutral-bg);color:var(--wy-neutral-fg);font-size:var(--wy-text-xs);font-weight:var(--wy-weight-medium);line-height:var(--wy-leading-tight);white-space:nowrap}}
.wy-badge__dot{{flex:none;width:calc(var(--wy-space-1) * 1.5);height:calc(var(--wy-space-1) * 1.5);border-radius:50%;background:currentColor}}
.wy-badge__dot--pulse{{animation:wy-pulse 2.4s var(--wy-ease) infinite}}
.wy-badge--info{{background:var(--wy-info-bg);border-color:var(--wy-info-border);color:var(--wy-info-fg)}}
.wy-badge--success{{background:var(--wy-success-bg);border-color:var(--wy-success-border);color:var(--wy-success-fg)}}
.wy-badge--warning{{background:var(--wy-warning-bg);border-color:var(--wy-warning-border);color:var(--wy-warning-fg)}}
.wy-badge--danger{{background:var(--wy-danger-bg);border-color:var(--wy-danger-border);color:var(--wy-danger-fg)}}
.wy-root .wy-btn{{display:inline-flex;align-items:center;justify-content:center;gap:var(--wy-space-2);min-height:var(--wy-space-8);margin:0;padding:var(--wy-space-1) var(--wy-space-3);border:1px solid var(--wy-border-control);border-radius:var(--wy-radius-md);background:var(--wy-surface);color:var(--wy-text);font:inherit;font-size:var(--wy-text-sm);font-weight:var(--wy-weight-medium);line-height:var(--wy-leading-tight);text-decoration:none;white-space:nowrap;cursor:pointer}}
.wy-root .wy-btn:hover{{background:var(--wy-surface-sunken);color:var(--wy-text)}}
.wy-root .wy-btn--primary{{background:var(--wy-accent);border-color:var(--wy-accent);color:var(--wy-text-on-accent)}}
.wy-root .wy-btn--primary:hover{{background:var(--wy-accent-hover);border-color:var(--wy-accent-hover);color:var(--wy-text-on-accent)}}
.wy-btn-group{{display:flex;flex-wrap:wrap;gap:var(--wy-space-2)}}
.wy-code{{margin:0 0 var(--wy-space-4);padding:var(--wy-space-3) var(--wy-space-4);border:1px solid var(--wy-border);border-radius:var(--wy-radius-lg);background:var(--wy-surface-sunken);color:var(--wy-text);font-family:var(--wy-font-mono);font-size:var(--wy-text-sm);line-height:var(--wy-leading);white-space:pre-wrap;overflow-wrap:anywhere}}
.wy-steps{{margin:0 0 var(--wy-space-2);padding:0;list-style:none}}
.wy-steps > li{{display:grid;grid-template-columns:auto 1fr;gap:var(--wy-space-3);padding:var(--wy-space-3) 0;border-top:1px solid var(--wy-border)}}
.wy-steps p{{margin:0}}
.wy-steps .wy-code{{margin:var(--wy-space-2) 0 0}}
.wy-steps__n{{display:inline-flex;align-items:center;justify-content:center;width:var(--wy-space-6);height:var(--wy-space-6);border:1px solid var(--wy-border-strong);border-radius:var(--wy-radius-md);background:var(--wy-surface-sunken);color:var(--wy-text);font-family:var(--wy-font-mono);font-size:var(--wy-text-xs);font-weight:var(--wy-weight-medium)}}
.wy-foot{{display:flex;flex-wrap:wrap;align-items:center;gap:var(--wy-space-3);color:var(--wy-text-muted);font-size:var(--wy-text-sm)}}
.wy-mono{{font-family:var(--wy-font-mono);font-variant-numeric:tabular-nums}}
.wy-muted{{color:var(--wy-text-muted)}}
.wy-text-sm{{font-size:var(--wy-text-sm)}}
@keyframes wy-pulse{{50%{{opacity:0.4}}}}
@media (prefers-reduced-motion: reduce){{.wy-badge__dot--pulse{{animation:none}}}}
/* /wy:tokens */
</style></head><body class="wy-root"><div class="wy-page">
<div class="wy-card">
<span class="wy-badge wy-badge--info"><span class="wy-badge__dot wy-badge__dot--pulse"></span>{badge}</span>
<h1 class="wy-card__title">{title}</h1>
<p>{lead}</p>
</div>
<div class="wy-foot"><span class="wy-logo"><svg class="wy-logo__mark" width="24" height="24" viewBox="0 0 24 24" aria-hidden="true"><rect width="24" height="24" rx="6" fill="var(--wy-accent)"></rect><path d="M4.5 8 8 17 12 5 16 17 19.5 8" fill="none" stroke="var(--wy-text-on-accent)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"></path></svg><span class="wy-logo__text">Warpyard</span></span><a href="{dash}">Dashboard</a></div>
</div></body></html>"""


def _wake_html(host: str, *, badge: str, title: str, lead: str, refresh: int | None) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return _WAKE_PAGE.format(
        refresh=meta,
        badge=html.escape(badge),
        title=html.escape(title),
        lead=lead,
        dash=html.escape(get_settings().PUBLIC_URL.rstrip("/")),
    )


def _instance_for_host(db: Session, host: str) -> Instance | None:
    """The live instance serving `host` via an active route; a branch-preview hostname
    (<slug>--<host>) resolves to its parent host."""
    for candidate in (host, host.split("--", 1)[1] if "--" in host else None):
        if not candidate:
            continue
        row = db.execute(
            select(Instance)
            .join(HttpRoute, HttpRoute.instance_id == Instance.id)
            .where(
                func.lower(HttpRoute.hostname) == candidate,
                HttpRoute.status == "active",
                Instance.status.notin_(states.TERMINAL_STATES),
            )
            .limit(1)
        ).first()
        if row:
            return row[0]
    return None


@router.get("/wake", response_class=HTMLResponse)
def wake(request: Request, db: Session = Depends(get_db)):
    """The page a sleeping server's visitors land on. Enqueues the wake (once) and answers a
    503 "waking up…" page that refreshes itself every 6s until the edge flips the route back
    to the VM. The edge sends the visited hostname as X-Wy-Host (Host is the fallback)."""
    host = (request.headers.get("x-wy-host") or request.headers.get("host") or "").split(":")[0].lower().strip(".")
    hdrs = {"Cache-Control": "no-store"}
    if not ratelimit.allow("wake", ratelimit.client_key(request)):
        page = _wake_html(
            host, badge="Slow down", title="Too many requests", lead="Give it a minute and try again.", refresh=60
        )
        return HTMLResponse(page, status_code=429, headers={**hdrs, "Retry-After": "60"})
    safe_host = html.escape(host)
    instance = _instance_for_host(db, host)
    if instance is None:
        page = _wake_html(
            host,
            badge="Not found",
            title="No server here",
            lead=f"Nothing is bound to <code>{safe_host}</code>.",
            refresh=None,
        )
        return HTMLResponse(page, status_code=404, headers=hdrs)
    if instance.status == states.SLEEPING and autosleep.wake(db, instance, via="visit"):
        db.commit()
    if instance.status == states.SLEEPING or autosleep.waking(instance):
        page = _wake_html(
            host,
            badge="Waking up",
            title=f"Waking up {host}…",
            lead=f"This server sleeps when idle. It's booting now — this takes about a minute, and this page reloads itself. <code>{safe_host}</code> will appear as soon as it's up.",
            refresh=6,
        )
        return HTMLResponse(page, status_code=503, headers={**hdrs, "Retry-After": "6"})
    # awake (the edge is a poll behind): reload lands on the real site once the route flips
    page = _wake_html(host, badge="Ready", title=f"{host} is awake", lead="Taking you there…", refresh=3)
    return HTMLResponse(page, status_code=200, headers=hdrs)
