#!/usr/bin/env python3
"""Warpyard edge agent — runs ON the edge box (Atlanta Linode).

Polls the control plane's GET /edge/routes over the WireGuard tunnel, renders one
Caddy snippet per HTTP route into /etc/caddy/routes.d/, and reloads Caddy only when
the rendered set changes. The on-demand-TLS authorizer reads the same snippets, so a
host can get a cert exactly when it has a route (no wildcard cert, no DNS token here).

Config via env:
  WARPYARD_CP_URL    e.g. http://10.66.0.2:8000   (control plane, reachable over WG)
  WARPYARD_EDGE_TOKEN  shared bearer (matches control plane EDGE_SYNC_TOKEN)
  WARPYARD_POLL       seconds between polls (default 15)
"""

import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

SITES_DIR = "/var/lib/warpyard-sites"  # static sites: <hostname>/<sha256>/…, `current` -> a version
SITE_MAX_BYTES = 30_000_000  # belt to the control plane's cap (app/config.py SITE_MAX_BYTES)
SITE_MAX_FILES = 1200
ROUTES_DIR = "/etc/caddy/routes.d"  # edge-terminated hosts (reverse_proxy to VM:80)
CADDYFILE = "/etc/caddy/Caddyfile"
L4_DIR = "/etc/caddy/layer4.d"  # passthrough hosts (SNI -> VM:443, edge never decrypts)
CP_URL = os.environ.get("WARPYARD_CP_URL", "http://10.66.0.2:8000")
TOKEN = os.environ.get("WARPYARD_EDGE_TOKEN", "")
POLL = int(os.environ.get("WARPYARD_POLL", "15"))
# where Caddy reaches the control plane for the default-favicon fallback (same upstream
# the app.example.com block proxies to)
CP_PROXY = os.environ.get("WARPYARD_CP_PROXY", "192.0.2.55:8000")
# The platform's own hosts are never rendered as tenant routes, whatever the control plane
# sends — a passthrough snippet for app.<base> would hijack the dashboard's TLS stream (layer4
# matches before the terminator). Mirrors PLATFORM_SUBDOMAINS in app/config.py (the control
# plane refuses those server names up front; this is the belt to that braces).
# WARPYARD_PLATFORM_HOSTS adds full hostnames (comma-separated).
BASE_DOMAIN = os.environ.get("WARPYARD_BASE_DOMAIN", "example.com").lower()
PLATFORM_SUBDOMAINS = ("app", "mcp", "edge", "www", "status", "ssh", "tunnel")
PLATFORM_HOSTS = frozenset(
    {BASE_DOMAIN, *(f"{s}.{BASE_DOMAIN}" for s in PLATFORM_SUBDOMAINS)}
    | {h.strip().lower() for h in os.environ.get("WARPYARD_PLATFORM_HOSTS", "").split(",") if h.strip()}
)


def is_platform_host(hostname: str) -> bool:
    return (hostname or "").strip().lower().rstrip(".") in PLATFORM_HOSTS


def fetch():
    req = urllib.request.Request(f"{CP_URL}/edge/routes", headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
_UPSTREAM_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){3}:[0-9]{1,5}")


def matcher_name(host: str) -> str:
    """A Caddy matcher name unique to `host`. Sanitising alone is not: a-b.x.tld and a.b.x.tld
    both become a_b_x_tld, Caddy refuses a matcher defined twice, and one tenant's pair of
    custom domains would then fail every later reload for the whole edge. The hash suffix
    keeps the readable part and makes the name collision-free."""
    safe = "".join(c if c.isalnum() else "_" for c in host)
    return f"{safe}_{hashlib.sha256(host.encode()).hexdigest()[:8]}"


def valid_route(route: dict) -> bool:
    """This agent writes the hostname into a file name and into Caddy config as root, so it
    checks the shape itself instead of trusting the control plane's validation."""
    host = route.get("hostname")
    if not isinstance(host, str) or len(host) > 253 or not _HOST_RE.fullmatch(host):
        return False
    for key in ("upstream", "https_upstream"):
        value = route.get(key)
        if value is not None and not (isinstance(value, str) and _UPSTREAM_RE.fullmatch(value)):
            return False
    return True


def render_snippet(route: dict) -> str:
    host = route["hostname"]
    safe = matcher_name(host)
    label = host.split(".")[0]
    # /favicon.ico tries the tenant first; a miss (no favicon / site down) falls back to
    # the control plane's generated monogram so every site gets a tab icon by default
    return (
        f"@{safe} host {host}\n"
        f"handle @{safe} {{\n"
        f"\t@{safe}_fav path /favicon.ico\n"
        f"\thandle @{safe}_fav {{\n"
        f"\t\treverse_proxy {route['upstream']} {{\n"
        f"\t\t\t@favmiss status 403 404 405 500 502 503\n"
        f"\t\t\thandle_response @favmiss {{\n"
        f"\t\t\t\trewrite * /fav/{label}.png\n"
        f"\t\t\t\treverse_proxy {CP_PROXY}\n"
        f"\t\t\t}}\n"
        f"\t\t}}\n"
        f"\t}}\n"
        f"\thandle {{\n"
        f"\t\treverse_proxy {route['upstream']}\n"
        f"\t}}\n"
        f"}}\n"
    )


def render_gated_snippet(route: dict) -> str:
    """An edge-terminated host behind platform auth. Every request is forward-auth'd to the
    control plane's /edge/gate; an unauthenticated visitor is bounced to the Warpyard login.
    The one /__wygate path (the login handoff that plants the gate cookie) skips forward_auth
    so it can't loop. `route {}` preserves forward_auth-before-reverse_proxy ordering."""
    host = route["hostname"]
    safe = matcher_name(host)
    # gating always edge-terminates and reverse-proxies to the VM's plain :80 — the same path
    # every edge-terminated site uses (a passthrough server must serve :80 to be gated).
    return (
        f"@{safe} host {host}\n"
        f"handle @{safe} {{\n"
        f"\t@{safe}_wygate path /__wygate\n"
        f"\thandle @{safe}_wygate {{\n"
        f"\t\treverse_proxy {CP_PROXY}\n"
        f"\t}}\n"
        f"\thandle {{\n"
        f"\t\troute {{\n"
        f"\t\t\tforward_auth {CP_PROXY} {{\n"
        f"\t\t\t\turi /edge/gate\n"
        f"\t\t\t\theader_up X-Wy-Host {{host}}\n"
        f"\t\t\t\theader_up X-Wy-Uri {{uri}}\n"
        f"\t\t\t}}\n"
        f"\t\t\treverse_proxy {route['upstream']}\n"
        f"\t\t}}\n"
        f"\t}}\n"
        f"}}\n"
    )


def _wake_proxy(indent: str) -> str:
    """Send the request to the control plane's wake endpoint (which enqueues the wake and
    answers the auto-refreshing "waking up…" page). X-Wy-Host carries the visited host."""
    return (
        f"{indent}rewrite * /edge/wake\n"
        f"{indent}reverse_proxy {CP_PROXY} {{\n"
        f"{indent}\theader_up X-Wy-Host {{host}}\n"
        f"{indent}}}\n"
    )


def render_wake_snippet(route: dict) -> str:
    """A sleeping (auto-sleep) host. The VM is powered off, so instead of proxying to it every
    request goes to the control plane's /edge/wake, which starts the server and serves a 503
    "waking up…" page that reloads itself; once the server is running the next poll renders
    the normal snippet again. Always edge-terminated — a passthrough host's own cert can't
    answer while its VM is off, so the edge serves it (issuing an on-demand cert if it has
    none). A gated host stays gated: forward_auth runs before the wake handler, so only
    signed-in members can wake it. Favicon still falls back to the platform monogram."""
    host = route["hostname"]
    safe = matcher_name(host)
    label = host.split(".")[0]
    if route.get("gated"):
        return (
            f"@{safe} host {host}\n"
            f"handle @{safe} {{\n"
            f"\t@{safe}_wygate path /__wygate\n"
            f"\thandle @{safe}_wygate {{\n"
            f"\t\treverse_proxy {CP_PROXY}\n"
            f"\t}}\n"
            f"\thandle {{\n"
            f"\t\troute {{\n"
            f"\t\t\tforward_auth {CP_PROXY} {{\n"
            f"\t\t\t\turi /edge/gate\n"
            f"\t\t\t\theader_up X-Wy-Host {{host}}\n"
            f"\t\t\t\theader_up X-Wy-Uri {{uri}}\n"
            f"\t\t\t}}\n" + _wake_proxy("\t\t\t") + "\t\t}\n"
            "\t}\n"
            "}\n"
        )
    return (
        f"@{safe} host {host}\n"
        f"handle @{safe} {{\n"
        f"\t@{safe}_fav path /favicon.ico\n"
        f"\thandle @{safe}_fav {{\n"
        f"\t\trewrite * /fav/{label}.png\n"
        f"\t\treverse_proxy {CP_PROXY}\n"
        f"\t}}\n"
        f"\thandle {{\n" + _wake_proxy("\t\t") + "\t}\n"
        "}\n"
    )


def render_preview(route: dict) -> str:
    """Branch previews for a push-to-deploy host: any <slug>--<host> hostname is edge-
    terminated and proxied to the VM's :80, whose Caddy maps the slug to a preview dir.
    Pattern-matched — no per-branch state anywhere. The `# wy-preview` marker line is
    parsed by the authorizer, which only lets a preview hostname get a cert after the VM
    confirms that preview actually exists (a bare pattern-approve would let anyone mint
    certs for made-up slugs and burn the Let's Encrypt quota)."""
    host = route["hostname"]
    safe = matcher_name(host)
    host_re = host.replace(".", "\\.")
    # while the server sleeps, previews wake it too (the wake endpoint maps <slug>--<host> back
    # to <host>); the marker line stays so the authorizer's cert gate keeps working
    body = _wake_proxy("\t") if route.get("sleeping") else f"\treverse_proxy {route['upstream']}\n"
    return (
        f"# wy-preview {host} {route['upstream']}\n"
        f"@wyprev_{safe} header_regexp Host ^[a-z0-9-]+--{host_re}$\n"
        f"handle @wyprev_{safe} {{\n" + body + "}\n"
    )


# ── static sites: files on this box, no upstream ────────────────────────────────────
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_SITE_SEG_RE = re.compile(r"[A-Za-z0-9_@()+,=~!\[\] -][A-Za-z0-9._@()+,=~!\[\] -]{0,99}")
SITE_404 = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>Not found</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
    "background:#0e1115;color:#f7f8fa;font-family:ui-sans-serif,system-ui,sans-serif}p{color:#9aa3b0}"
    "</style><div style='text-align:center'><h1>404</h1><p>There's no page at this address.</p></div>"
)


def valid_site(site: dict) -> bool:
    host, sha = site.get("hostname"), site.get("sha256")
    return (
        isinstance(host, str)
        and len(host) <= 253
        and bool(_HOST_RE.fullmatch(host))
        and isinstance(sha, str)
        and bool(_SHA_RE.fullmatch(sha))
        and isinstance(site.get("name"), str)
        and site["name"] == host.split(".")[0]
    )


def safe_member(name: str) -> bool:
    """A zip member this agent will write: a plain relative path of plain segments."""
    parts = name.split("/")
    return 0 < len(parts) <= 12 and all(_SITE_SEG_RE.fullmatch(p) for p in parts)


def unpack_site(data: bytes, dest: str) -> None:
    """Extract a site bundle into `dest` (must not exist). Every member is re-checked here —
    this runs as root on the box that faces the internet, whatever the control plane sent."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        if len(infos) > SITE_MAX_FILES or sum(i.file_size for i in infos) > SITE_MAX_BYTES:
            raise ValueError("bundle over the size caps")
        if any(
            i.is_dir() or not safe_member(i.filename) or (i.external_attr >> 16) & 0o170000 == 0o120000 for i in infos
        ):
            raise ValueError("bundle has a member this agent won't write")
        os.makedirs(dest, mode=0o755)
        for i in infos:
            path = os.path.join(dest, *i.filename.split("/"))
            os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
            with z.open(i) as src, open(path, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(path, 0o644)
    if not os.path.exists(os.path.join(dest, "404.html")):
        with open(os.path.join(dest, "404.html"), "w") as f:
            f.write(SITE_404)


def fetch_site(name: str) -> bytes:
    req = urllib.request.Request(f"{CP_URL}/edge/sites/{name}.zip", headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read(SITE_MAX_BYTES + 1)


def sync_sites(sites: list) -> list:
    """Make SITES_DIR hold exactly the given sites at the given versions; returns the sites
    that are ready to serve (a bundle that can't be fetched or is refused keeps the version
    already on disk, or is left out)."""
    if not sites and not os.path.isdir(SITES_DIR):
        return []  # nothing to serve and nothing to clean up
    os.makedirs(SITES_DIR, mode=0o755, exist_ok=True)
    ready, keep = [], set()
    for site in sites:
        if not valid_site(site) or is_platform_host(site["hostname"]):
            print(f"refusing malformed site {site.get('hostname')!r}", file=sys.stderr, flush=True)
            continue
        host, sha = site["hostname"], site["sha256"]
        base = os.path.join(SITES_DIR, host)
        current = os.path.join(base, "current")
        keep.add(host)
        try:
            if not os.path.isdir(os.path.join(base, sha)):
                data = fetch_site(site["name"])
                if hashlib.sha256(data).hexdigest() != sha:
                    raise ValueError("bundle does not match its sha256")
                os.makedirs(base, mode=0o755, exist_ok=True)
                tmp = os.path.join(base, f".tmp-{sha}")
                shutil.rmtree(tmp, ignore_errors=True)
                unpack_site(data, tmp)
                os.rename(tmp, os.path.join(base, sha))
            if os.path.realpath(current) != os.path.realpath(os.path.join(base, sha)):
                link = os.path.join(base, ".current-new")
                if os.path.lexists(link):
                    os.remove(link)
                os.symlink(sha, link)
                os.replace(link, current)  # atomic swap: a request sees the old or the new, never neither
            for entry in os.listdir(base):  # older versions
                if entry not in (sha, "current"):
                    shutil.rmtree(os.path.join(base, entry), ignore_errors=True)
        except Exception as e:  # noqa: BLE001 — one bad bundle must not stop the others
            print(f"site {host}: {e}", file=sys.stderr, flush=True)
        if os.path.isdir(current):
            ready.append(site)
    for entry in os.listdir(SITES_DIR):
        if entry not in keep:
            shutil.rmtree(os.path.join(SITES_DIR, entry), ignore_errors=True)
    return ready


def render_site(site: dict) -> str:
    """Serve a static site from disk: /about finds about.html or about/index.html (a folder
    is never a match by itself — try_files rewrites to its index, so the `not file` test below
    only fires for a real miss), anything missing gets the site's 404.html with a 404 status."""
    host = site["hostname"]
    safe = matcher_name(host)
    return (
        f"@{safe} host {host}\n"
        f"handle @{safe} {{\n"
        f"\troot * {SITES_DIR}/{host}/current\n"
        f"\theader X-Content-Type-Options nosniff\n"
        f"\ttry_files {{path}} {{path}}/index.html {{path}}.html\n"
        f"\t@{safe}_missing not file {{path}}\n"
        f"\thandle @{safe}_missing {{\n"
        f"\t\trewrite * /404.html\n"
        f"\t\tfile_server {{\n"
        f"\t\t\tstatus 404\n"
        f"\t\t}}\n"
        f"\t}}\n"
        f"\tfile_server\n"
        f"}}\n"
    )


def render_l4(route: dict) -> str:
    """A caddy-l4 SNI-passthrough snippet: forward this host's encrypted :443 straight to the
    VM's own Caddy (which holds the cert). Imported inside the global `layer4 { :443 { ... } }`
    block, ahead of the default route that hands everything else to the local terminator."""
    host = route["hostname"]
    safe = matcher_name(host)
    if route.get("proxy_protocol"):
        # PROXY v2 header first, so the VM sees the visitor's address (Instance.proxy_protocol;
        # the VM's Caddy must already accept it from the edge or its HTTPS breaks)
        return (
            f"@{safe} tls sni {host}\nroute @{safe} {{\n\tproxy {{\n"
            f"\t\tproxy_protocol v2\n\t\tupstream {route['https_upstream']}\n\t}}\n}}\n"
        )
    return f"@{safe} tls sni {host}\nroute @{safe} {{\n\tproxy {route['https_upstream']}\n}}\n"


def _sync_dir(directory: str, suffix: str, desired: dict) -> bool:
    """Reconcile `directory` to exactly `desired` ({filename: content}); True if anything changed."""
    os.makedirs(directory, exist_ok=True)
    changed = False
    existing = set(os.listdir(directory)) if os.path.isdir(directory) else set()
    for fname in existing - desired.keys():
        if fname.endswith(suffix):
            os.remove(os.path.join(directory, fname))
            changed = True
    for fname, content in desired.items():
        path = os.path.join(directory, fname)
        old = open(path).read() if os.path.exists(path) else None
        if old != content:
            with open(path, "w") as f:
                f.write(content)
            changed = True
    return changed


def sync(state: dict) -> bool:
    """Write route snippets; return True if anything changed on disk. Each HTTP route goes to
    exactly one dir: passthrough hosts -> layer4.d (SNI->VM:443), the rest -> routes.d (edge
    terminates, reverse_proxy VM:80)."""
    routes = []
    for r in state.get("http", []):
        if not valid_route(r):
            print(f"refusing malformed route {r.get('hostname')!r}", file=sys.stderr, flush=True)
            continue
        if is_platform_host(r.get("hostname", "")):
            print(f"refusing route for platform host {r.get('hostname')!r}", file=sys.stderr, flush=True)
            continue
        routes.append(r)
    # a sleeping host is always edge-terminated (its VM is off) and shows the wake page
    terminate = {
        f"{r['hostname']}.caddy": (
            render_wake_snippet(r)
            if r.get("sleeping")
            else render_gated_snippet(r)
            if r.get("gated")
            else render_snippet(r)
        )
        for r in routes
        if r.get("sleeping") or not r.get("passthrough")
    }
    # previews are always edge-terminated (the VM's own cert only covers its main
    # hostname) and never rendered for gated hosts — a preview must not bypass the gate
    terminate.update(
        {
            f"wy-previews-{r['hostname']}.caddy": render_preview(r)
            for r in routes
            if r.get("previews") and not r.get("gated")
        }
    )
    # static sites: bundles are fetched and unpacked first; only a site whose files are on
    # disk gets a snippet (and so a certificate). A site never shadows a real route.
    taken = {r["hostname"] for r in routes}
    for site in sync_sites([x for x in state.get("sites", []) if x.get("hostname") not in taken]):
        terminate[f"site-{site['hostname']}.caddy"] = render_site(site)
    passthrough = {
        f"{r['hostname']}.l4": render_l4(r) for r in routes if r.get("passthrough") and not r.get("sleeping")
    }
    before = (_read_dir(ROUTES_DIR, ".caddy"), _read_dir(L4_DIR, ".l4"))
    changed_t = _sync_dir(ROUTES_DIR, ".caddy", terminate)
    changed_l4 = _sync_dir(L4_DIR, ".l4", passthrough)
    if not (changed_t or changed_l4):
        return False
    err = validate_caddy()
    if err is None:
        return True
    # Never leave a config on disk that Caddy rejects: the running server keeps the last good
    # one, but the next restart would not come back. Put the previous snippets back and say so
    # on every poll until the control plane's data is fixed.
    _sync_dir(ROUTES_DIR, ".caddy", before[0])
    _sync_dir(L4_DIR, ".l4", before[1])
    print(f"ROUTE SYNC REJECTED, previous config kept: caddy validate failed: {err}", file=sys.stderr, flush=True)
    return False


def _read_dir(directory: str, suffix: str) -> dict:
    if not os.path.isdir(directory):
        return {}
    out = {}
    for fname in os.listdir(directory):
        if fname.endswith(suffix):
            with open(os.path.join(directory, fname)) as f:
                out[fname] = f.read()
    return out


def validate_caddy() -> str | None:
    """None when the config on disk is loadable, else the last lines of Caddy's complaint."""
    if shutil.which("caddy") is None:  # not on the edge (tests)
        return None
    try:
        res = subprocess.run(
            ["caddy", "validate", "--config", CADDYFILE, "--adapter", "caddyfile"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    if res.returncode == 0:
        return None
    return " | ".join((res.stderr or res.stdout).strip().splitlines()[-3:])


def reload_caddy():
    res = subprocess.run(["caddy", "reload", "--config", CADDYFILE, "--force"], check=False)
    if res.returncode != 0:
        print(f"caddy reload FAILED (exit {res.returncode}); running config unchanged", file=sys.stderr, flush=True)


# ---- L4 (TCP) forwards: one socat systemd unit per mapping, edge:public -> tenant:target
# over WG. socat originates the inner connection from the edge, so return routing needs no
# DNAT/masquerade and UFW just needs the public port opened. ----
UNIT_PREFIX = "warpyard-fwd-"
# A UDP flow has no end: socat's per-peer child relays until it is idle this long, then exits.
# Without it every peer ever seen (players, server-browser queries, scanners) kept a process and
# a socket for good — ~1,400 on 2026-10-06 (issue #12).
UDP_IDLE = 300
# Every forward unit (one prefix drop-in, so TCP forwards change without a restart): a bind that
# fails is retried every 2 s for good. systemd's default gave up after 5 starts in 10 s and the
# port stayed dead with nothing saying so (UDP 40007, 2026-10-06).
DROPIN_DIR = f"/etc/systemd/system/{UNIT_PREFIX}.service.d"
DROPIN = "[Unit]\nStartLimitIntervalSec=0\n\n[Service]\nRestartSec=2\n"
# The forward bands are never ephemeral source ports: a relay child's outgoing socket took
# 40007 and the forward published there later could not bind (issue #12).
RESERVED_PORTS = "30000-49999"
SYSCTL_FILE = "/etc/sysctl.d/90-warpyard-forward-bands.conf"


def _sh(*args):
    subprocess.run(args, check=False, capture_output=True)


def _unit_proto_port(unit: str) -> tuple[str, str]:
    # 'warpyard-fwd-tcp-25084' -> ('tcp','25084'); legacy 'warpyard-fwd-2201' -> ('tcp','2201')
    parts = unit[len(UNIT_PREFIX) :].split("-")
    if len(parts) == 2 and parts[0] in ("tcp", "udp"):
        return parts[0], parts[1]
    return "tcp", parts[-1]


def forward_unit(proto: str, port: int, upstream: str) -> str:
    """The systemd unit of one forward. A TCP unit's text is what it has always been (a change
    would restart every TCP forward on the next sync); UDP children time out (UDP_IDLE)."""
    if proto == "udp":
        cmd = f"/usr/bin/socat -T {UDP_IDLE} UDP-LISTEN:{port},fork,reuseaddr UDP:{upstream}"
    else:
        cmd = f"/usr/bin/socat TCP-LISTEN:{port},fork,reuseaddr TCP:{upstream}"
    return (
        f"[Unit]\nDescription=Warpyard {proto.upper()} forward {port}\nAfter=network.target\n\n"
        f"[Service]\nExecStart={cmd}\n"
        f"Restart=always\n\n[Install]\nWantedBy=multi-user.target\n"
    )


def ensure_forward_policy() -> None:
    """The retry drop-in for every forward unit and the reserved forward bands, idempotent."""
    os.makedirs(DROPIN_DIR, exist_ok=True)
    path = os.path.join(DROPIN_DIR, "10-retry.conf")
    if (open(path).read() if os.path.exists(path) else None) != DROPIN:
        with open(path, "w") as f:
            f.write(DROPIN)
        _sh("systemctl", "daemon-reload")
    want = (
        "# Warpyard edge: forward bands are never ephemeral source ports (issue #12)\n"
        f"net.ipv4.ip_local_reserved_ports = {RESERVED_PORTS}\n"
    )
    if (open(SYSCTL_FILE).read() if os.path.exists(SYSCTL_FILE) else None) != want:
        with open(SYSCTL_FILE, "w") as f:
            f.write(want)
    try:
        with open("/proc/sys/net/ipv4/ip_local_reserved_ports") as f:
            live = f.read().strip()
        if live != RESERVED_PORTS:
            with open("/proc/sys/net/ipv4/ip_local_reserved_ports", "w") as f:
                f.write(RESERVED_PORTS)
    except OSError:
        pass


# ── cloud firewall: per-forward source allow-lists, as ufw rules ───────────────────────
# What this agent last applied per forward unit ({unit: [cidr, …]}; [] = open to anyone). A
# unit absent from the file is one from before allow-lists existed: open, i.e. [].
FW_STATE = "/var/lib/warpyard-edge/firewall.json"


def clean_cidrs(value) -> list:
    """Sorted, valid IPv4 CIDRs from the control plane's list — anything else is dropped here,
    because every entry becomes an argument to ufw run as root."""
    out = set()
    for raw in value if isinstance(value, list) else []:
        try:
            net = ipaddress.ip_network(str(raw), strict=False)
        except ValueError:
            continue
        if net.version == 4 and net.prefixlen >= 8:
            out.add(str(net))
    return sorted(out)[:16]


def fw_rules(proto: str, port: int, cidrs: list) -> list:
    """The ufw rule specs (argument lists after `ufw allow` / `ufw delete allow`) that let
    `cidrs` — or anyone, when empty — reach one forward."""
    if not cidrs:
        return [[f"{port}/{proto}"]]
    return [["from", c, "to", "any", "port", str(port), "proto", proto] for c in cidrs]


def _load_fw_state() -> dict:
    try:
        with open(FW_STATE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_fw_state(state: dict) -> None:
    os.makedirs(os.path.dirname(FW_STATE), mode=0o755, exist_ok=True)
    tmp = FW_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, sort_keys=True)
    os.replace(tmp, FW_STATE)


def sync_firewall(want: dict, allow: dict, gone: set | None = None) -> None:
    """Bring each forward's ufw rules to its allow-list. New rules go in before old ones come
    out, so narrowing a list never opens a gap and widening never shuts the owner out.
    A forward this agent has no record of (first run after an upgrade, or a lost state file)
    is treated as unknown: its rules are (re)applied, and a restricted one has the plain open
    rule removed in case an older agent left it."""
    state = _load_fw_state()
    changed = False
    for unit, (proto, port, _upstream) in want.items():
        new = allow.get(unit, [])
        known = unit in state
        old = state.get(unit, [])
        if known and new == old:
            continue
        for spec in fw_rules(proto, port, new):
            _sh("ufw", "allow", *spec)
        stale = fw_rules(proto, port, old) if known else (fw_rules(proto, port, []) if new else [])
        for spec in stale:
            if spec not in fw_rules(proto, port, new):
                _sh("ufw", "delete", "allow", *spec)
        if known or new:
            print(f"firewall {unit}: {', '.join(new) or 'anyone'}", flush=True)
        state[unit] = new
        changed = True
    for unit in (set(state) | set(gone or ())) - set(want):
        proto, port = _unit_proto_port(unit)
        for spec in fw_rules(proto, int(port), state.get(unit, [])):
            _sh("ufw", "delete", "allow", *spec)
        state.pop(unit, None)
        changed = True
    if changed:
        try:
            _save_fw_state(state)
        except OSError as e:
            print(f"firewall state not saved: {e}", file=sys.stderr, flush=True)


def sync_l4(mappings: list) -> None:
    want = {}  # unit name -> (proto, public_port, upstream)
    allow = {}  # unit name -> cleaned source allow-list
    for m in mappings:
        proto = m.get("protocol")
        if proto not in ("tcp", "udp"):
            continue
        port = int(m["public_port"])
        want[f"{UNIT_PREFIX}{proto}-{port}"] = (proto, port, m["upstream"])
        allow[f"{UNIT_PREFIX}{proto}-{port}"] = clean_cidrs(m.get("allow"))

    have = set()
    for f in os.listdir("/etc/systemd/system"):
        if f.startswith(UNIT_PREFIX) and f.endswith(".service"):
            have.add(f[:-8])

    changed = False
    gone = have - want.keys()
    # remove stale forwards (incl. legacy un-protoed unit names)
    for unit in gone:
        proto, port = _unit_proto_port(unit)
        _sh("systemctl", "disable", "--now", f"{unit}.service")
        try:
            os.remove(f"/etc/systemd/system/{unit}.service")
        except FileNotFoundError:
            pass
        changed = True

    # add/refresh wanted forwards
    for unit, (proto, port, upstream) in want.items():
        path = f"/etc/systemd/system/{unit}.service"
        content = forward_unit(proto, port, upstream)
        old = open(path).read() if os.path.exists(path) else None
        if old != content:
            with open(path, "w") as f:
                f.write(content)
            changed = True
            if old is not None:
                _sh("systemctl", "daemon-reload")
            _sh("systemctl", "enable", "--now", f"{unit}.service")
            _sh("systemctl", "restart", f"{unit}.service")

    if changed:
        _sh("systemctl", "daemon-reload")
        print(f"synced {len(want)} L4 forwards", flush=True)
    sync_firewall(want, allow, gone)
    # a forward that died before the retry drop-in (or for any reason) is started again
    for unit in want:
        if subprocess.run(["systemctl", "is-failed", "--quiet", f"{unit}.service"]).returncode == 0:
            _sh("systemctl", "reset-failed", f"{unit}.service")
            _sh("systemctl", "start", f"{unit}.service")
            print(f"restarted failed forward {unit}", flush=True)


# ── public status page: status.<base domain>, served from this box ─────────────────────
# The agent is the outside observer: every poll it notes whether the control plane answered,
# whether hosted servers answer over the tunnel, and whether the SSH gateway is listening,
# keeps per-day tallies for the uptime bars, and writes one small JSON file that the static
# page (edge/status/index.html) reads. Nothing here needs the control plane to be up.
STATUS_DIR = "/var/lib/warpyard-status"
STATUS_KEEP_DAYS = 90
GATEWAY_PORT = int(os.environ.get("WARPYARD_GW_PORT", "2222"))
COMPONENTS = (
    ("servers", "Hosted sites and servers"),
    ("control", "Dashboard, API and MCP"),
    ("provisioning", "Creating and changing servers"),
    ("gateway", "SSH gateway and tunnels"),
)
_CANARY_RE = re.compile(r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{1,5}")


def tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_ts(value) -> float | None:
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


class StatusBook:
    """Current state + daily history of each public component."""

    def __init__(self, directory: str = STATUS_DIR) -> None:
        self.dir = directory
        self.history: dict = self._load()
        self.since: dict = {}  # component -> (state, epoch it began)
        self.last: dict = {}  # last control-plane status payload (kept across its outages)
        self.flushed = 0.0

    def _load(self) -> dict:
        try:
            with open(os.path.join(self.dir, "history.json")) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def in_maintenance(self, now: float) -> bool:
        """An announced window is open: by the control plane's word, or — when it can't be
        asked — by the clock, for a window it announced before going quiet."""
        for w in self.last.get("maintenance") or []:
            start, end = _parse_ts(w.get("starts_at")), _parse_ts(w.get("ends_at"))
            if w.get("status") == "active":
                return True
            if w.get("status") == "scheduled" and start and end and start <= now <= end:
                return True
        return False

    def observe(self, cp_ok: bool, payload: dict | None, now: float | None = None, probe=tcp_ok) -> dict:
        now = now or time.time()
        if cp_ok and isinstance(payload, dict):
            self.last = payload
        canaries = [c for c in self.last.get("canaries") or [] if isinstance(c, str) and _CANARY_RE.fullmatch(c)][:3]
        servers = None
        if canaries:
            servers = any(probe(c.rsplit(":", 1)[0], int(c.rsplit(":", 1)[1])) for c in canaries)
        hypervisor = self.last.get("hypervisor") if cp_ok else None
        raw = {
            "servers": servers,
            "control": cp_ok,
            "provisioning": (cp_ok and hypervisor) if hypervisor is not None else (False if not cp_ok else None),
            "gateway": probe("127.0.0.1", GATEWAY_PORT, 2.0),
        }
        maint = self.in_maintenance(now)
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        components = []
        for cid, name in COMPONENTS:
            ok = raw[cid]
            state = "unknown" if ok is None else "ok" if ok else ("maintenance" if maint else "down")
            if state in ("ok", "down"):  # maintenance and unknown don't count for or against
                tally = self.history.setdefault(cid, {}).setdefault(day, [0, 0])
                tally[0] += 1 if ok else 0
                tally[1] += 1
            if self.since.get(cid, ("", 0))[0] != state:
                self.since[cid] = (state, now)
            components.append(
                {
                    "id": cid,
                    "name": name,
                    "state": state,
                    "since": int(self.since[cid][1]),
                    "days": self._days(cid, now),
                }
            )
        states_now = {c["state"] for c in components}
        overall = (
            "maintenance"
            if maint
            else "outage"
            if raw["servers"] is False or (raw["servers"] is None and not cp_ok)
            else "degraded"
            if "down" in states_now
            else "ok"
        )
        doc = {
            "updated": int(now),
            "overall": overall,
            "components": components,
            "maintenance": [
                {k: w.get(k) for k in ("status", "starts_at", "ends_at", "message")}
                for w in (self.last.get("maintenance") or [])[:6]
                if isinstance(w, dict)
            ],
        }
        self._write(doc, now)
        return doc

    def _days(self, cid: str, now: float) -> list:
        """[[YYYY-MM-DD, percent-or-None], …] oldest first, STATUS_KEEP_DAYS long."""
        hist = self.history.get(cid, {})
        out = []
        for back in range(STATUS_KEEP_DAYS - 1, -1, -1):
            day = time.strftime("%Y-%m-%d", time.gmtime(now - back * 86400))
            ok, total = hist.get(day, [0, 0])
            out.append([day, round(100 * ok / total, 2) if total else None])
        return out

    def _write(self, doc: dict, now: float) -> None:
        try:
            os.makedirs(self.dir, mode=0o755, exist_ok=True)
            tmp = os.path.join(self.dir, ".status.json.tmp")
            with open(tmp, "w") as f:
                json.dump(doc, f, separators=(",", ":"))
            os.chmod(tmp, 0o644)
            os.replace(tmp, os.path.join(self.dir, "status.json"))
            if now - self.flushed >= 300:
                cutoff = time.strftime("%Y-%m-%d", time.gmtime(now - STATUS_KEEP_DAYS * 86400))
                for cid in list(self.history):
                    self.history[cid] = {d: v for d, v in self.history[cid].items() if d >= cutoff}
                tmp = os.path.join(self.dir, ".history.json.tmp")
                with open(tmp, "w") as f:
                    json.dump(self.history, f, separators=(",", ":"))
                os.replace(tmp, os.path.join(self.dir, "history.json"))
                self.flushed = now
        except OSError as e:
            print(f"status page not written: {e}", file=sys.stderr, flush=True)


def main():
    ensure_forward_policy()
    last_hash = None
    book = StatusBook()
    while True:
        try:
            state = fetch()
        except (urllib.error.URLError, OSError, ValueError) as e:
            # the control plane didn't answer (or answered garbage): that IS a status
            print(f"poll error: {e}", file=sys.stderr, flush=True)
            book.observe(False, None)
            time.sleep(POLL)
            continue
        try:
            status = state.pop("status", None)  # changes on its own clock: not part of the route hash
            book.observe(True, status)
            h = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
            if h != last_hash:
                if sync(state):
                    reload_caddy()
                    print(f"synced {len(state.get('http', []))} routes, reloaded caddy", flush=True)
                sync_l4(state.get("l4", []))
                last_hash = h
        except Exception as e:  # noqa: BLE001 — keep the agent alive whatever a sync throws
            print(f"sync error: {e}", file=sys.stderr, flush=True)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
