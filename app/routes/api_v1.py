"""Public REST API (v1), authenticated with API keys. This is what a user points their AI
or scripts at. Thin HTTP layer over app.service (the same domain logic the MCP server uses)."""

import json
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import guest, mailer, maintenance, service
from app.api_auth import admin_api_user, api_user
from app.config import get_settings
from app.database import get_db
from app.models import User

router = APIRouter(prefix="/api/v1", tags=["api"])


class CreateBody(BaseModel):
    name: str = Field(pattern=service.LABEL_RE, max_length=63)
    plan: str
    image: str
    # end-to-end TLS (VM terminates its own HTTPS; edge sees ciphertext only). None = default
    # by image (on for os/app, off for games). encrypted = disk on the at-rest-encrypted pool.
    tls_passthrough: bool | None = None
    encrypted: bool = False
    # optional `#cloud-config` YAML mapping applied on first boot (VM images only; hostname/
    # users/ssh_authorized_keys are platform-owned and rejected). See docs/CLOUD-CONFIG.md.
    user_data: str | None = None


class ResizeBody(BaseModel):
    plan: str


class SshKeyBody(BaseModel):
    name: str = ""
    public_key: str


class DomainBody(BaseModel):
    hostname: str


class PortBody(BaseModel):
    protocol: str  # tcp | udp
    port: int  # the port the server listens on (a public edge port is allocated)
    # optional: the exact public port (self-serve band; free for this protocol; the other
    # protocol may hold it on this same server only) — docs/NETWORK.md
    public_port: int | None = None


class BackupsBody(BaseModel):
    enabled: bool


class RestoreBody(BaseModel):
    backup_id: str  # a volid from GET /servers/{id}/backups


class SnapshotBody(BaseModel):
    name: str = ""  # optional label; sanitized into the snapshot name


class SaveImageBody(BaseModel):
    name: str  # DNS-safe label, ≤ 32 chars; the image slug becomes u<user id>-<name>


class RestartScheduleBody(BaseModel):
    enabled: bool
    at: str | None = None  # "HH:MM" 24-hour UTC; defaults to 09:00 when first enabled


class MetadataBody(BaseModel):
    notes: str | None = None  # up to 2000 characters; "" clears; omit to leave as is
    tags: list[str] | None = None  # up to 8, each [a-z0-9-] up to 24; [] clears; omit to leave as is


class ProtectionBody(BaseModel):
    enabled: bool


class AutosleepBody(BaseModel):
    days: int  # 1-30 idle days before sleeping; 0 disables


class MonitoringBody(BaseModel):
    enabled: bool


class AutoSnapshotsBody(BaseModel):
    enabled: bool


class PreviewsBody(BaseModel):
    enabled: bool


class PrivateNetworkBody(BaseModel):
    enabled: bool


class AdminUserPatch(BaseModel):
    max_instances: int | None = None
    max_vcpus: int | None = None
    max_disk_gb: int | None = None
    max_invites: int | None = None
    is_admin: bool | None = None


class PlatformBody(BaseModel):
    members_can_invite: bool | None = None
    maintenance_message: str | None = None
    read_only: bool | None = None
    feature_readonly_keys: bool | None = None
    feature_delete_protection: bool | None = None
    feature_notes_tags: bool | None = None
    feature_site_history: bool | None = None
    feature_account_activity: bool | None = None


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except service.ServiceError as e:
        raise HTTPException(e.status, e.message) from e


@router.get("/account")
def whoami(request: Request, user: User = Depends(api_user), db: Session = Depends(get_db)):
    # key_scope: what the key making this call may do ("full" or "read")
    return {**service.account_info(db, user), "key_scope": request.state.api_key_scope}


def _read_only(request: Request) -> bool:
    """Is this request made with a read-only API key?"""
    return getattr(request.state, "api_key_scope", "full") != "full"


def _without_secrets(request: Request, data, *fields: str):
    """A read-only key reads state, not credentials: blank the named fields for it."""
    if _read_only(request) and isinstance(data, dict):
        data = {**data, **{f: None for f in fields if f in data}}
    return data


@router.get("/account/activity")
def account_activity(
    request: Request,
    limit: int = 50,
    kind: str = "all",
    before: int | None = None,
    user: User = Depends(api_user),
    db: Session = Depends(get_db),
):
    """The caller's own recent account events (sign-ins, key and server changes), newest first.
    `kind` = all | signins | other; `before` = an event id, to page back. Needs a full-access
    key: sign-in history is not something a read-only key gets."""
    if _read_only(request):
        raise HTTPException(403, "The activity log needs a full-access API key.")
    return _guard(service.account_activity, db, user, limit, kind, before)


@router.get("/ai-key")
def get_ai_key(request: Request, user: User = Depends(api_user), db: Session = Depends(get_db)):
    # the AI key is itself a credential: a read-only key sees that it exists, not its value
    return _without_secrets(request, service.get_ai_key(db, user, with_usage=True), "key")


@router.post("/ai-key")
def enable_ai_key(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.enable_ai_key, db, user)


@router.post("/ai-key/rotate")
def rotate_ai_key(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.rotate_ai_key, db, user)


@router.delete("/ai-key")
def disable_ai_key(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.disable_ai_key, db, user)


@router.get("/plans")
def list_plans(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return service.list_plans(db)


@router.get("/images")
def list_images(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return service.list_images(db, user)


@router.delete("/images/{slug}")
def delete_image(slug: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.delete_image, db, user, slug)


@router.get("/servers")
def list_servers(tag: str | None = None, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return service.list_servers(db, user, tag=tag)


@router.get("/servers/{server_id}")
def get_server(server_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.get_server, db, user, server_id)


@router.post("/servers", status_code=202)
def create_server(body: CreateBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(
        service.create_server,
        db,
        user,
        body.name,
        body.plan,
        body.image,
        tls_passthrough=body.tls_passthrough,
        encrypted=body.encrypted,
        user_data=body.user_data,
    )


@router.post("/servers/{server_id}/actions/{action}", status_code=202)
def server_action(server_id: int, action: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.server_action, db, user, server_id, action)


@router.post("/servers/{server_id}/resize", status_code=202)
def resize_server(server_id: int, body: ResizeBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.resize_server, db, user, server_id, body.plan)


# ── account SSH keys (installed on servers you create; add before creating a server) ──
@router.get("/account/ssh-keys")
def list_ssh_keys(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return service.list_ssh_keys(db, user)


@router.post("/account/ssh-keys", status_code=201)
def add_ssh_key(body: SshKeyBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.add_ssh_key, db, user, body.name, body.public_key)


@router.delete("/account/ssh-keys/{key_id}")
def delete_ssh_key(key_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.remove_ssh_key, db, user, key_id)


# ── backups (nightly PBS backups + on-demand; restore replaces the server's disk) ──
@router.get("/servers/{server_id}/backups")
def list_backups(server_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_backups, db, user, server_id)


@router.put("/servers/{server_id}/backups")
def set_backups(server_id: int, body: BackupsBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.set_backups, db, user, server_id, body.enabled)


@router.post("/servers/{server_id}/backups/actions/backup", status_code=202)
def backup_now(server_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.backup_now, db, user, server_id)


@router.post("/servers/{server_id}/backups/actions/restore", status_code=202)
def restore_backup(server_id: int, body: RestoreBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.restore_backup, db, user, server_id, body.backup_id)


# ── custom domains ──
@router.get("/servers/{server_id}/domains")
def list_domains(server_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_domains, db, user, server_id)


@router.post("/servers/{server_id}/domains", status_code=201)
def add_domain(server_id: int, body: DomainBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.add_domain, db, user, server_id, body.hostname)


@router.delete("/servers/{server_id}/domains/{hostname}")
def delete_domain(server_id: int, hostname: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.remove_domain, db, user, server_id, hostname)


# ── static sites (served by the edge, no server) ──
class SiteFilesBody(BaseModel):
    files: dict[str, str]


@router.get("/sites")
def list_sites(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_sites, db, user)


@router.put("/sites/{name}")
async def publish_site(name: str, request: Request, user: User = Depends(api_user), db: Session = Depends(get_db)):
    """Create or replace a site. Body is either the zipped folder (Content-Type: application/zip,
    e.g. `curl -T site.zip`) or JSON `{"files": {"index.html": "<h1>hi</h1>", …}}`."""
    cap = get_settings().SITE_MAX_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap + 1_000_000:
        raise HTTPException(413, f"The upload is too big; the limit is {cap // 1_000_000} MB.")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > cap + 1_000_000:
            raise HTTPException(413, f"The upload is too big; the limit is {cap // 1_000_000} MB.")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json":
        try:
            body = SiteFilesBody.model_validate_json(raw)
        except ValueError:
            raise HTTPException(422, 'Send {"files": {"index.html": "…"}} with text contents.') from None
        return _guard(service.publish_site, db, user, name, files=body.files)
    return _guard(service.publish_site, db, user, name, zip_bytes=raw)


@router.get("/sites/{name}/versions")
def list_site_versions(name: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_site_versions, db, user, name)


@router.post("/sites/{name}/versions/{version_id}/actions/rollback")
def rollback_site(name: str, version_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.rollback_site, db, user, name, version_id)


@router.delete("/sites/{name}")
def delete_site(name: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.delete_site, db, user, name)


# ── tunnels (a local port on a public URL, through the SSH gateway) ──
class TunnelBody(BaseModel):
    name: str = Field(max_length=63)


@router.get("/tunnels")
def list_tunnels(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_tunnels, db, user)


@router.post("/tunnels", status_code=201)
def create_tunnel(body: TunnelBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.create_tunnel, db, user, body.name)


@router.delete("/tunnels/{tunnel_id}")
def delete_tunnel(tunnel_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.delete_tunnel, db, user, tunnel_id)


# ── ports (self-serve raw TCP/UDP forwards) ──
@router.get("/servers/{server_id}/ports")
def list_ports(server_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_ports, db, user, server_id)


@router.post("/servers/{server_id}/ports", status_code=201)
def open_port(server_id: int, body: PortBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.open_port, db, user, server_id, body.protocol, body.port, body.public_port)


class PortAccessBody(BaseModel):
    allow_from: list[str] = Field(default_factory=list, max_length=32)


@router.put("/servers/{server_id}/ports/{mapping_id}/access")
def set_port_access(
    server_id: int, mapping_id: int, body: PortAccessBody, user: User = Depends(api_user), db: Session = Depends(get_db)
):
    return _guard(service.set_port_access, db, user, server_id, mapping_id, body.allow_from)


@router.delete("/servers/{server_id}/ports/{mapping_id}")
def close_port(server_id: int, mapping_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.close_port, db, user, server_id, mapping_id)


# ── snapshots ──
@router.get("/servers/{server_id}/snapshots")
def list_snapshots(server_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.list_snapshots, db, user, server_id)


@router.post("/servers/{server_id}/snapshots", status_code=201)
def create_snapshot(server_id: int, body: SnapshotBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.create_snapshot, db, user, server_id, body.name)


@router.delete("/servers/{server_id}/snapshots/{name}")
def delete_snapshot(server_id: int, name: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.delete_snapshot, db, user, server_id, name)


@router.post("/servers/{server_id}/snapshots/{name}/actions/rollback", status_code=202)
def rollback_snapshot(server_id: int, name: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.rollback_snapshot, db, user, server_id, name)


# ── private images (save a server's disk as a template only you can create from) ──
@router.post("/servers/{server_id}/save-image", status_code=202)
def save_server_image(
    server_id: int, body: SaveImageBody, user: User = Depends(api_user), db: Session = Depends(get_db)
):
    return _guard(service.save_server_image, db, user, server_id, body.name)


# ── per-server settings ──
@router.put("/servers/{server_id}/restart-schedule")
def set_restart_schedule(
    server_id: int, body: RestartScheduleBody, user: User = Depends(api_user), db: Session = Depends(get_db)
):
    return _guard(service.set_restart_schedule, db, user, server_id, body.enabled, body.at)


@router.put("/servers/{server_id}/metadata")
def set_metadata(server_id: int, body: MetadataBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.set_metadata, db, user, server_id, notes=body.notes, tags=body.tags)


@router.put("/servers/{server_id}/protection")
def set_protection(server_id: int, body: ProtectionBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.set_protection, db, user, server_id, body.enabled)


@router.put("/servers/{server_id}/autosleep")
def set_autosleep(server_id: int, body: AutosleepBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.set_autosleep, db, user, server_id, body.days)


@router.put("/servers/{server_id}/auto-snapshots")
def set_auto_snapshots(
    server_id: int, body: AutoSnapshotsBody, user: User = Depends(api_user), db: Session = Depends(get_db)
):
    return _guard(service.set_auto_snapshots, db, user, server_id, body.enabled)


@router.put("/servers/{server_id}/previews")
def set_previews(server_id: int, body: PreviewsBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.set_previews, db, user, server_id, body.enabled)


# ── monitoring & metrics ──
@router.put("/servers/{server_id}/monitoring")
def set_monitoring(server_id: int, body: MonitoringBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    fn = service.enable_monitoring if body.enabled else service.disable_monitoring
    return _guard(fn, db, user, server_id)


@router.get("/servers/{server_id}/monitoring")
def get_monitoring(server_id: int, period: str = "24h", user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.monitoring_data, db, user, server_id, period)


@router.get("/servers/{server_id}/metrics")
def get_metrics(server_id: int, timeframe: str = "hour", user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.server_metrics, db, user, server_id, timeframe)


@router.get("/servers/{server_id}/stats")
def get_guest_stats(
    request: Request,
    server_id: int,
    timeframe: str = "hour",
    user: User = Depends(api_user),
    db: Session = Depends(get_db),
):
    # setup_command carries the server's stats token: not for a read-only key
    return _without_secrets(request, _guard(service.guest_stats, db, user, server_id, timeframe), "setup_command")


@router.post("/agent/report", include_in_schema=False)
async def agent_report(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    """A server's own stats report (the `stats` add-on). Authenticated by the per-server token
    the add-on was installed with, not an API key: it can only post numbers for that server."""
    auth = request.headers.get("authorization", "")
    body = await request.body()
    if not auth.lower().startswith("bearer ") or len(body) > guest.MAX_BODY:
        raise HTTPException(401 if len(body) <= guest.MAX_BODY else 413)
    try:
        raw = json.loads(body)
    except ValueError:
        raise HTTPException(422, "report must be JSON") from None
    try:
        out = guest.ingest(db, auth[7:].strip(), raw)
    except guest.GuestError as e:
        raise HTTPException(e.status, e.message) from e
    if a := out["alert"]:
        background.add_task(
            mailer.send_server_alert,
            a["to"],
            a["label"],
            a["hostname"],
            "disk-full",
            guest.alert_detail(a),
            a["server_id"],
        )
    return {"ok": True, "stored": out["stored"]}


# ── account settings ──
@router.put("/account/private-network")
def set_private_network(body: PrivateNetworkBody, user: User = Depends(api_user), db: Session = Depends(get_db)):
    return _guard(service.set_private_network, db, user, body.enabled)


# ── admin (an admin's API key only): people + platform switches ──
@router.get("/admin/users")
def admin_list_users(admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return _guard(service.admin_list_users, db, admin)


@router.get("/admin/users/{user_id}")
def admin_get_user(user_id: int, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return _guard(service.admin_get_user, db, admin, user_id)


@router.patch("/admin/users/{user_id}")
def admin_update_user(
    user_id: int, body: AdminUserPatch, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)
):
    return _guard(service.admin_update_user, db, admin, user_id, **body.model_dump())


@router.post("/admin/users/{user_id}/suspend")
def admin_suspend_user(user_id: int, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return _guard(service.admin_suspend_user, db, admin, user_id)


@router.post("/admin/users/{user_id}/unsuspend")
def admin_unsuspend_user(user_id: int, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return _guard(service.admin_unsuspend_user, db, admin, user_id)


class MaintenanceBody(BaseModel):
    starts_at: datetime  # ISO 8601; a time without an offset is read as UTC
    minutes: int = Field(ge=5, le=1440)
    message: str = Field(default="", max_length=300)
    notify: bool = True


@router.get("/admin/maintenance")
def admin_list_maintenance(admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return maintenance.list_windows(db)


@router.post("/admin/maintenance", status_code=201)
def admin_create_maintenance(
    body: MaintenanceBody, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)
):
    try:
        return maintenance.create(db, admin, body.starts_at, body.minutes, body.message, body.notify)
    except maintenance.MaintenanceError as e:
        raise HTTPException(422, str(e)) from e


@router.delete("/admin/maintenance/{window_id}")
def admin_cancel_maintenance(window_id: int, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    try:
        return maintenance.cancel(db, admin, window_id)
    except maintenance.MaintenanceError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/admin/platform")
def admin_get_platform(admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return service.platform_settings(db)


@router.put("/admin/platform")
def admin_set_platform(body: PlatformBody, admin: User = Depends(admin_api_user), db: Session = Depends(get_db)):
    return _guard(service.admin_set_platform, db, admin, **body.model_dump())
