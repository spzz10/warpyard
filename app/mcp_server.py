"""MCP server (Streamable HTTP) that lets a user's AI manage their Warpyard servers.

It is an OAuth 2.1 *resource server*: it validates the Bearer tokens minted by the control
plane's authorization server (app.oauth) against the shared DB, and every tool acts strictly
as the token's owner. The actual work goes through app.service — the same domain logic the
REST API uses — so there is one source of truth for quotas and the state machine."""

from urllib.parse import urlparse

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from app import oauth, service
from app.config import get_settings
from app.database import SessionLocal
from app.models import User

_settings = get_settings()
_mcp_host = urlparse(_settings.MCP_URL).netloc  # e.g. mcp.example.com
# The request Host header the edge forwards is the public MCP host; also allow local calls.
_ALLOWED_HOSTS = [_mcp_host, "localhost", "127.0.0.1", "localhost:8000", "127.0.0.1:8000"]
_ALLOWED_ORIGINS = [_settings.MCP_URL, f"https://{_mcp_host}"]

INSTRUCTIONS = """Manage the user's Warpyard cloud servers (a self-hosted VM host).
Use list_plans / list_images to see what's available, list_servers to see what they have,
then create_server / server_action / resize_server to make changes. Creating, rebuilding,
resizing and destroying are asynchronous — the call returns immediately and the server's
status moves through provisioning/booting to running; poll get_server to watch it settle.
Destroy and rebuild are irreversible (they wipe the disk); confirm with the user first.
Nightly off-host backups are an opt-in per server (set_backups); restore_backup replaces
the server's current disk with a restore point and is destructive — confirm first.
Snapshots are instant local restore points (create/rollback/delete); rollback is destructive
too. save_server_image turns a VM into a private image (list_images shows it as `private`)
to create more servers from. Before a resize, restore or scheduled restart the platform takes an
automatic safety snapshot (listed with auto=true; newest 3 kept; set_auto_snapshots opts out).
get_metrics shows CPU/memory/network history as the host sees it; get_server_stats shows
what the server reports about itself (real memory use, disk space) once its stats add-on is
set up; enable_monitoring adds uptime checks with
email alerts (via PoppaPing). Per-server settings: set_restart_schedule (nightly reboot,
player-aware on game servers), set_autosleep (power off after N idle days, wake on the first
web visit — status "sleeping"; server_action start wakes it too), set_delete_protection (a
lock: destroy and rebuild are refused while a server's `protected` is true; never turn it off
unless the user asks).
enable_ai_key mints a personal key for the platform's OpenAI-compatible AI endpoint
(platform GPU, best-effort, rate-limited) — works from servers or the user's own machine."""


class WarpyardTokenVerifier(TokenVerifier):
    """Validate an opaque wyt_ access token by looking it up in the shared OAuth token table."""

    async def verify_token(self, token: str) -> AccessToken | None:
        with SessionLocal() as db:
            user = oauth.user_for_token(db, token)
            if not user:
                return None
            return AccessToken(
                token=token,
                client_id=f"user:{user.id}",
                scopes=[oauth.SCOPE],
                subject=str(user.id),
            )


mcp = FastMCP(
    name="Warpyard",
    instructions=INSTRUCTIONS,
    stateless_http=True,  # each request is self-contained; simplest to run behind the edge
    streamable_http_path="/mcp",
    token_verifier=WarpyardTokenVerifier(),
    auth=AuthSettings(
        issuer_url=AnyHttpUrl(_settings.PUBLIC_URL),
        resource_server_url=AnyHttpUrl(_settings.MCP_URL),
        required_scopes=[oauth.SCOPE],
    ),
    transport_security=TransportSecuritySettings(
        allowed_hosts=_ALLOWED_HOSTS,
        allowed_origins=_ALLOWED_ORIGINS,
    ),
)


def _user(db) -> User:
    tok = get_access_token()
    user = db.get(User, int(tok.subject)) if tok else None
    if not user or user.status != "active":
        raise ValueError("Not authenticated.")
    return user


def _run(fn, *a, **kw):
    """Run a service call as the authenticated user, turning rule violations into plain text
    the model can relay to the user rather than an opaque protocol error."""
    with SessionLocal() as db:
        user = _user(db)
        try:
            return fn(db, user, *a, **kw)
        except service.ServiceError as e:
            return {"error": e.message}


@mcp.tool()
def whoami() -> dict:
    """Show the signed-in account: email, how many servers are in use, and the server limit."""
    with SessionLocal() as db:
        return service.account_info(db, _user(db))


@mcp.tool()
def get_ai_key() -> dict:
    """The account's API key for Warpyard's shared AI endpoint (an OpenAI-compatible /v1
    API on platform GPU hardware, best-effort). Returns the key, endpoint URL, model
    names and usage — or enabled:false if the account hasn't enabled it yet."""
    return _run(service.get_ai_key, with_usage=True)


@mcp.tool()
def enable_ai_key() -> dict:
    """Enable the shared AI endpoint for this account: mints a personal API key (rate-limited;
    works from any server or the user's own machine). Idempotent — returns the existing key
    if one is already active."""
    return _run(service.enable_ai_key)


@mcp.tool()
def rotate_ai_key() -> dict:
    """Replace the account's AI key with a fresh one. The old key stops working — anything
    using it must be updated. Confirm with the user first."""
    return _run(service.rotate_ai_key)


@mcp.tool()
def disable_ai_key() -> dict:
    """Revoke the account's AI key entirely. Anything using it stops working immediately.
    Confirm with the user first."""
    return _run(service.disable_ai_key)


@mcp.tool()
def get_account_activity(limit: int = 50, kind: str = "all") -> list[dict] | dict:
    """The user's own recent account activity, newest first: sign-ins (with the address they
    came from), failed sign-ins, password and two-factor changes, API and SSH keys created or
    removed, servers and sites created, changed and deleted. `kind`: "signins" for sign-in and
    credential events only, "other" for the rest, "all" for both. `limit` up to 200. Use it to
    answer "what happened on my account" or to check for sign-ins the user does not recognise.
    Answers 404 when the platform has not enabled the activity log."""
    return _run(service.account_activity, limit, kind)


@mcp.tool()
def list_plans() -> list[dict]:
    """List the server sizes (plans) that can be created, with their specs."""
    with SessionLocal() as db:
        _user(db)
        return service.list_plans(db)


@mcp.tool()
def list_images() -> list[dict]:
    """List the images a server can be created from. `virt` says what each builds:
    "qemu" = a full VM, "lxc" = a lightweight container (starts in seconds, tiny memory
    footprint, shares the host kernel — pick a VM for the strongest isolation). Entries with
    `private: true` / `owner: "you"` are the user's own saved images (see save_server_image);
    their `status` is building → active (usable) or error, and `min_disk_gb` is the plan disk
    they need."""
    with SessionLocal() as db:
        return service.list_images(db, _user(db))


@mcp.tool()
def save_server_image(server_id: int, name: str) -> dict:
    """Save a server's disk as a PRIVATE image the user can create new servers from (VMs only,
    server must be running or stopped; it keeps running). `name` is a lowercase label (≤ 32
    chars). Asynchronous: returns the image with status "building" — poll list_images until it
    is "active", then pass its slug to create_server with a plan whose disk is at least
    `min_disk_gb`. The copy carries everything on the disk (files, users, SSH keys). Limited
    per account; delete_image frees a slot."""
    return _run(service.save_server_image, server_id, name)


@mcp.tool()
def delete_image(slug: str) -> dict:
    """Delete one of the user's saved images by slug (see list_images). Refused while a server
    built from it still exists. Confirm with the user first — the saved disk copy is gone."""
    return _run(service.delete_image, slug)


@mcp.tool()
def list_servers(tag: str | None = None) -> list[dict]:
    """List the user's current servers with status, specs, public URL and SSH command, plus
    the user's own `notes` and `tags` on each. Pass `tag` to get only the servers carrying
    that tag (for example "prod")."""
    with SessionLocal() as db:
        return service.list_servers(db, _user(db), tag=tag)


@mcp.tool()
def get_server(server_id: int) -> dict:
    """Get one server by id, including its status, hostname, SSH command and private IP."""
    return _run(service.get_server, server_id)


@mcp.tool()
def create_server(
    name: str,
    plan: str,
    image: str,
    tls_passthrough: bool | None = None,
    encrypted: bool = False,
    user_data: str | None = None,
) -> dict:
    """Create a new server. `name` is a lowercase DNS label (becomes the server’s public hostname, <name>.<base domain>);
    `plan` and `image` are slugs from list_plans / list_images. SSH keys on the account are
    installed at creation — to get shell access for yourself, call add_ssh_key FIRST, then
    create the server.

    `tls_passthrough` (default: on for os/app images, off for games): the VM terminates its own
    HTTPS so the edge never sees plaintext; each uses one Let's Encrypt cert (50 new/week limit
    across the platform). Container (lxc) images don't support it — leave it unset for them
    (the edge terminates HTTPS instead). `encrypted` (default off): store the disk encrypted
    at rest — adds ~1 min to VM creation (full clone; containers pay no extra time).

    `user_data` (optional, VM images only — not lxc): a cloud-init cloud-config applied on
    first boot and again on rebuild. It MUST be a `#cloud-config` YAML mapping (e.g. keys
    `packages`, `package_update`, `runcmd`, `bootcmd`, `write_files`, `timezone`), max 32 KiB.
    The platform owns `hostname`, `fqdn`, `manage_etc_hosts`, `users`, `user`,
    `ssh_authorized_keys` and `disable_root` — a document setting any of them is rejected
    (add SSH keys with add_ssh_key instead). Returns the new server."""
    return _run(
        service.create_server,
        name,
        plan,
        image,
        tls_passthrough=tls_passthrough,
        encrypted=encrypted,
        user_data=user_data,
    )


@mcp.tool()
def list_ssh_keys() -> list[dict]:
    """List the SSH public keys on the account. These are installed on every server created
    afterwards, and re-installed when a server is rebuilt."""
    with SessionLocal() as db:
        return service.list_ssh_keys(db, _user(db))


@mcp.tool()
def add_ssh_key(name: str, public_key: str) -> dict:
    """Add an SSH public key to the account so you (or a user) can SSH into servers. `public_key`
    is a full key line like 'ssh-ed25519 AAAA… label'. It takes effect on servers created after
    this call (or on a server.action rebuild). To give yourself access: add your key, then
    create_server, then SSH in with the command from get_server."""
    return _run(service.add_ssh_key, name, public_key)


@mcp.tool()
def remove_ssh_key(key_id: int) -> dict:
    """Remove an SSH key from the account by its id (see list_ssh_keys). Existing servers keep it
    until rebuilt."""
    return _run(service.remove_ssh_key, key_id)


@mcp.tool()
def add_domain(server_id: int, hostname: str) -> dict:
    """Point a custom domain at a server (in addition to its free <name>.<base domain> address). If the
    domain's DNS already points at Warpyard's edge it goes active immediately; otherwise it's
    returned as 'pending' with the exact DNS record the user must create — HTTPS is issued
    automatically once that record resolves. Names under the platform base domain are not allowed."""
    return _run(service.add_domain, server_id, hostname)


@mcp.tool()
def list_domains(server_id: int) -> list[dict]:
    """List a server's custom domains and their status (active / pending, with the DNS record
    still needed for pending ones)."""
    return _run(service.list_domains, server_id)


@mcp.tool()
def remove_domain(server_id: int, hostname: str) -> dict:
    """Remove a custom domain from a server. The free platform address stays."""
    return _run(service.remove_domain, server_id, hostname)


@mcp.tool()
def set_port_access(server_id: int, mapping_id: int, allow_from: list[str]) -> dict:
    """Firewall one of a server's public ports: only the given IPv4 addresses or ranges
    (e.g. ["203.0.113.7", "198.51.100.0/24"]) may connect. An empty list opens it to anyone
    again. `mapping_id` is a port's `id` from list_ports — the SSH forward is one of them, so
    this is how to limit SSH to known addresses. Takes effect in about 30 seconds."""
    return _run(service.set_port_access, server_id, mapping_id, allow_from)


@mcp.tool()
def list_sites() -> list[dict]:
    """List the account's static sites: websites served by Warpyard with no server behind them."""
    return _run(service.list_sites)


@mcp.tool()
def publish_site(name: str, files: dict[str, str]) -> dict:
    """Publish a static website at https://<name>.<base domain> without creating a server.
    `files` maps each path to its text content and must include index.html, e.g.
    {"index.html": "<!doctype html>…", "css/site.css": "…"}. Calling it again with the same
    name replaces the whole site. Live in about 30 seconds. Prefer this over a server for any
    site that is only HTML, CSS and JavaScript."""
    return _run(service.publish_site, name, files=files)


@mcp.tool()
def list_site_versions(name: str) -> list[dict] | dict:
    """List a static site's earlier versions, newest first: each publish_site that changed the
    content keeps the version it replaced (the last 3). The current version is not listed.
    Answers 404 when the platform has not enabled site history."""
    return _run(service.list_site_versions, name)


@mcp.tool()
def rollback_site(name: str, version_id: int) -> dict:
    """Make an earlier version of a static site (an id from list_site_versions) current again,
    for example to undo a bad publish. The version that was live takes its place in the
    history, so this can be undone the same way. Live in about 30 seconds."""
    return _run(service.rollback_site, name, version_id)


@mcp.tool()
def delete_site(name: str) -> dict:
    """Delete a static site and free its name."""
    return _run(service.delete_site, name)


@mcp.tool()
def list_tunnels() -> list[dict]:
    """List the account's tunnels. A tunnel is a public https://<name>.<base domain> address
    for a port on the user's own computer; each entry carries the ssh command that attaches it."""
    return _run(service.list_tunnels)


@mcp.tool()
def create_tunnel(name: str) -> dict:
    """Create a tunnel called `name` (becomes https://<name>.<base domain>). Returns the ssh
    command the user runs on their own computer — replace 3000 with their app's local port.
    The address works only while that command is running. Needs an SSH key on the account."""
    return _run(service.create_tunnel, name)


@mcp.tool()
def delete_tunnel(tunnel_id: int) -> dict:
    """Delete a tunnel and free its name."""
    return _run(service.delete_tunnel, tunnel_id)


@mcp.tool()
def list_ports(server_id: int) -> list[dict]:
    """List a server's public port forwards (raw TCP/UDP through the edge). Includes the
    built-in ones (SSH, game ports — source 'system', not removable) and any extra ports the
    owner opened (source 'user'). Each row shows the public endpoint players/clients connect to."""
    return _run(service.list_ports, server_id)


@mcp.tool()
def open_port(server_id: int, protocol: str, port: int) -> dict:
    """Publish an extra TCP or UDP port a server listens on (e.g. a Minecraft voice-chat mod on
    udp 24454, RCON, a second service). A public edge port is allocated automatically and returned
    as `endpoint` — that's the address to connect to; it goes live within ~30 seconds. `port` is
    the port the server listens on. Limited per server; ports 22/25 are managed/blocked."""
    return _run(service.open_port, server_id, protocol, port)


@mcp.tool()
def close_port(server_id: int, mapping_id: int) -> dict:
    """Close a user-opened port forward by its id (see list_ports). Built-in system forwards
    (SSH, image game ports) can't be closed."""
    return _run(service.close_port, server_id, mapping_id)


@mcp.tool()
def list_backups(server_id: int) -> list[dict]:
    """List a server's off-host backups (restore points), newest first. Each has an id (pass
    to restore_backup), created_at, size and verification state."""
    return _run(service.list_backups, server_id)


@mcp.tool()
def set_backups(server_id: int, enabled: bool) -> dict:
    """Turn nightly off-host backups on or off for a server. When on, a backup is taken every
    night (kept 7 daily + 4 weekly) and the server keeps running during it."""
    return _run(service.set_backups, server_id, enabled)


@mcp.tool()
def backup_now(server_id: int) -> dict:
    """Take an off-host backup of a server right now (asynchronous; the server keeps running).
    Useful before a risky change. See list_backups for the result."""
    return _run(service.backup_now, server_id)


@mcp.tool()
def restore_backup(server_id: int, backup_id: str) -> dict:
    """Restore a server from a backup (id from list_backups). DESTRUCTIVE: the server's current
    disk is replaced with the restore point and it reboots — changes made since that backup are
    lost. Confirm with the user first. Asynchronous; poll get_server until it's running again."""
    return _run(service.restore_backup, server_id, backup_id)


@mcp.tool()
def list_snapshots(server_id: int) -> list[dict]:
    """List a server's snapshots (instant local restore points on the host). Entries with
    auto=true are the platform's automatic pre-action safety snapshots (wy-auto-*); they can
    be rolled back to or deleted like any other."""
    return _run(service.list_snapshots, server_id)


@mcp.tool()
def create_snapshot(server_id: int, name: str = "") -> dict:
    """Take an instant snapshot of a server (synchronous). `name` is an optional label.
    Snapshots live on the same host as the server — for an off-host copy use backup_now."""
    return _run(service.create_snapshot, server_id, name)


@mcp.tool()
def delete_snapshot(server_id: int, name: str) -> dict:
    """Delete a snapshot by name (see list_snapshots)."""
    return _run(service.delete_snapshot, server_id, name)


@mcp.tool()
def rollback_snapshot(server_id: int, name: str) -> dict:
    """Roll a server back to a snapshot. DESTRUCTIVE: changes made since that snapshot are
    lost and the server reboots — confirm with the user first. Asynchronous; poll get_server."""
    return _run(service.rollback_snapshot, server_id, name)


@mcp.tool()
def set_restart_schedule(server_id: int, enabled: bool, at: str | None = None) -> dict:
    """Turn a nightly automatic reboot on or off. `at` is "HH:MM" 24-hour UTC (defaults to
    09:00 when first enabled). Game servers restart player-aware: an occupied server waits
    until it's empty."""
    return _run(service.set_restart_schedule, server_id, enabled, at)


@mcp.tool()
def set_auto_snapshots(server_id: int, enabled: bool) -> dict:
    """Turn the automatic safety snapshot on or off for a server (on by default). When on,
    a disk-only snapshot is taken before every resize, backup restore and scheduled nightly
    restart, and only the newest 3 automatic ones are kept. Rebuild never snapshots (the
    guest is recreated) and rollback can't (a newer snapshot would block it on ZFS)."""
    return _run(service.set_auto_snapshots, server_id, enabled)


@mcp.tool()
def set_server_metadata(server_id: int, notes: str | None = None, tags: list[str] | None = None) -> dict:
    """Set a server's notes (free text, up to 2000 characters) and/or tags (up to 8; lowercase
    letters, digits and hyphens, up to 24 each). They are the user's own labels: use them to
    record what a server is for and to find it again with list_servers(tag=...). Leave an
    argument out to keep it as it is; "" or [] clears it. Answers 404 when the platform has
    not enabled notes and tags."""
    return _run(service.set_metadata, server_id, notes=notes, tags=tags)


@mcp.tool()
def set_delete_protection(server_id: int, enabled: bool) -> dict:
    """Lock a server against being wiped: while delete protection is on, server_action destroy
    and rebuild are refused (here, in the REST API and in the dashboard) until it is turned off
    again. Use it on servers that hold data the user would not want to lose. Turning it OFF
    removes a safeguard the user put there — only do that when the user asks for it in so many
    words. Answers 404 when the platform has not enabled the feature (unlocking still works)."""
    return _run(service.set_protection, server_id, enabled)


@mcp.tool()
def set_autosleep(server_id: int, days: int) -> dict:
    """Scale-to-zero: power a server off after `days` (1-30) days with no real traffic or CPU,
    and wake it automatically on the first visit to its web address (visitors see a "waking
    up" page for about a minute). `days` = 0 turns it off. A sleeping server shows status
    "sleeping" (never confused with one the user stopped); server_action start wakes it now.
    Raw TCP/UDP ports (SSH, game ports) can't wake it — only web visits do. Game servers with
    players online are never put to sleep."""
    return _run(service.set_autosleep, server_id, days)


@mcp.tool()
def set_previews(server_id: int, enabled: bool) -> dict:
    """Enable/disable branch-preview URLs for a push-to-deploy server: git push any non-main
    branch → it serves at https://<branch>--<label>.example.com (delete the branch to tear
    it down; 10 max). The server needs push-to-deploy v2 first — new web servers have it;
    older ones run the updater shown on the dashboard's Add-ons tab. Not available on gated
    servers (a preview would bypass the gate)."""
    return _run(service.set_previews, server_id, enabled)


@mcp.tool()
def enable_monitoring(server_id: int) -> dict:
    """Turn on uptime monitoring with email alerts for a server (checks the site, game port
    or SSH — whichever fits the server). Runs on PoppaPing under the user's own account; one
    is provisioned for their email automatically if they don't have one connected."""
    return _run(service.enable_monitoring, server_id)


@mcp.tool()
def disable_monitoring(server_id: int) -> dict:
    """Turn off uptime monitoring for a server (removes its check and alerts)."""
    return _run(service.disable_monitoring, server_id)


@mcp.tool()
def get_monitoring(server_id: int, period: str = "24h") -> dict:
    """Uptime % , up/down check counts and response-time history for a monitored server.
    `period` is one of 24h, 7d, 30d, 90d."""
    return _run(service.monitoring_data, server_id, period)


@mcp.tool()
def get_metrics(server_id: int, timeframe: str = "hour") -> dict:
    """CPU %, memory and network history for a server, straight from the host.
    `timeframe` is one of hour, day, week. Points may contain nulls where the server was off."""
    return _run(service.server_metrics, server_id, timeframe)


@mcp.tool()
def get_server_stats(server_id: int, timeframe: str = "hour") -> dict:
    """What a server reports about itself: memory really in use (cache not counted), how full
    each disk is, load, and their history (`timeframe`: hour, day, week). Needs the stats
    add-on on the server; while `agent.installed` is false, run `setup_command` once from a
    machine that has SSH access to it. The owner gets an email when a disk passes 90%."""
    return _run(service.guest_stats, server_id, timeframe)


@mcp.tool()
def set_private_network(enabled: bool) -> dict:
    """Let the user's own servers reach each other over the private network. Applies to all
    their servers immediately."""
    return _run(service.set_private_network, enabled)


@mcp.tool()
def server_action(server_id: int, action: str) -> dict:
    """Run a lifecycle action on a server. `action` is one of: start, stop, reboot, rebuild,
    destroy. rebuild and destroy wipe the disk and are irreversible — confirm with the user."""
    return _run(service.server_action, server_id, action)


@mcp.tool()
def resize_server(server_id: int, plan: str) -> dict:
    """Move a server to a different plan (slug from list_plans). Disk can only grow, and the
    server reboots as part of the resize."""
    return _run(service.resize_server, server_id, plan)


# ASGI app for the Streamable HTTP transport, mounted by app.main. The parent app must run
# `mcp.session_manager.run()` in its lifespan (main.py does this).
mcp_app = mcp.streamable_http_app()
