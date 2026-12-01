"""Domain operations shared by the REST API (api_v1) and the MCP server. Framework-free:
takes a db Session + the acting User, returns plain dicts, and raises ServiceError on rule
violations so each caller can map it to its own error shape (HTTP status / MCP text)."""

import base64
import contextlib
import ipaddress
import logging
import re
import struct
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import (
    aihub,
    capacity,
    cfdns,
    cloudconfig,
    dns_check,
    gamequery,
    guest,
    lockout,
    mailer,
    maintenance,
    poppaping,
    ratelimit,
    settings_store,
    sites,
    states,
    twofactor,
    usage,
    vmstats,
)
from app.config import get_settings
from app.jobs import queue
from app.models import (
    AiKey,
    EdgeMapping,
    Event,
    HttpRoute,
    Image,
    Instance,
    Invite,
    Job,
    Plan,
    SshKey,
    StaticSite,
    StaticSiteBlob,
    StaticSiteVersion,
    Tunnel,
    User,
    utcnow,
)

# rough first-boot install time per game (minutes, incl. boot + download) — drives the
# self-clearing "still installing" hint on the connect card so a slow first boot (CS2 pulls
# ~30 GB) doesn't look stuck. A hint, not a readiness check.
log = logging.getLogger(__name__)

GAME_INSTALL_MINUTES = {
    "minecraft": 4,
    "minecraft-bedrock": 3,
    "factorio": 2,
    "valheim": 6,
    "cs": 5,
    "cs2": 30,
}
DEFAULT_INSTALL_MINUTES = 5

LABEL_RE = r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"
# a single DNS label: letters/digits/hyphen, not starting/ending with a hyphen
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
FQDN_RE = re.compile(rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})+$")
ACTIONS = {"start", "stop", "reboot", "rebuild", "destroy"}
DEPLOY_IMAGE_SLUG = "web-2404"  # push-to-deploy golden image

# Per-virt capability map. Features listed here only work for the named guest types;
# anything gated on it must raise a clear ServiceError for other types rather than
# silently half-working. New per-server features MUST consult this (add an entry even
# when the answer is "both" so the decision is recorded).
VIRT_CAPS = {
    # end-to-end TLS is injected via a cloud-init vendor snippet — LXC has no cloud-init,
    # so containers are always edge-terminated (still HTTPS to the visitor)
    "tls_passthrough": {"qemu"},
    # user cloud-config is injected as the cloud-init user-data snippet — same story
    "user_data": {"qemu"},
    # "save server as image" full-clones + templates a VM; containers provision from tarballs,
    # not template clones, and pct has no key-injection on clone — no CT path yet
    "save_image": {"qemu"},
    # auto-sleep drives the guest through the same power verbs and rrd metrics both types have
    "autosleep": {"qemu", "lxc"},
}


def virt_supports(virt: str, feature: str) -> bool:
    return virt in VIRT_CAPS.get(feature, {"qemu", "lxc"})


class ServiceError(Exception):
    """A rule violation. `status` mirrors HTTP semantics (404/409/422/429)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def require_writable(db: Session | None = None) -> None:
    """THE read-only guard: called first thing by every function that writes or enqueues a
    job. While the admin has `read_only` on (People → Platform), changes are refused with a
    503 and the maintenance message; reads keep working. Admin operations themselves are
    exempt (they're how the switch gets turned back off)."""
    window = maintenance.banner(db)
    if window and window["state"] == "active":
        note = f" {window['message']}" if window["message"] else ""
        raise ServiceError(
            503, f"Maintenance is in progress until about {window['ends']} UTC — changes are paused.{note}"
        )
    if settings_store.get("read_only", db=db):
        msg = str(settings_store.get("maintenance_message", db=db) or "").strip()
        raise ServiceError(503, ("Warpyard is in maintenance right now — changes are paused. " + msg).strip())


def capacity_error() -> ServiceError:
    return ServiceError(
        409,
        f"Warpyard is at capacity right now — try a smaller plan or email {get_settings().CONTACT_EMAIL}.",
    )


# Per-user brake on job-creating mutations (create / power verbs / rebuild / destroy / resize /
# restore / rollback / save-image): at most ratelimit.LIMITS["mutate"] per ratelimit.WINDOW,
# and at most MAX_ACTIVE_JOBS_PER_USER jobs queued or running at once. Lives here so the
# dashboard, REST API and MCP all share it — a looping AI client can't hammer the hypervisor.
MAX_ACTIVE_JOBS_PER_USER = 5


def _throttle_mutation(db: Session, user: User) -> None:
    """Call right before enqueueing — after validation, so a typo doesn't burn a slot."""
    active = db.scalar(
        select(func.count(Job.id))
        .join(Instance, Job.instance_id == Instance.id)
        .where(Instance.user_id == user.id, Job.status.in_(queue.ACTIVE_JOB_STATUSES))
    )
    if (active or 0) >= MAX_ACTIVE_JOBS_PER_USER:
        raise ServiceError(429, "Too many changes in flight — wait for the current ones to finish.")
    if not ratelimit.allow("mutate", f"user:{user.id}"):
        raise ServiceError(429, "Too many changes in a short time — wait a few minutes.")


def domain_json(r: HttpRoute) -> dict:
    out = {"id": r.id, "hostname": r.hostname, "status": r.status, "url": f"https://{r.hostname}"}
    if r.status == "pending":
        out["dns_record"] = dns_check.required_record(r.hostname)  # what the user must create
    return out


def _ssh_port(i: Instance) -> int | None:
    m = next((m for m in i.edge_mappings if m.protocol == "tcp" and m.target_port == 22), None)
    return m.public_port if m else None


def parse_ports(csv: str) -> list[tuple[str, int]]:
    """'tcp:25565,udp:2456' -> [('tcp',25565),('udp',2456)]. Ignores junk."""
    out = []
    for tok in (csv or "").split(","):
        tok = tok.strip().lower()
        if ":" not in tok:
            continue
        proto, _, port = tok.partition(":")
        if proto in ("tcp", "udp") and port.isdigit():
            out.append((proto, int(port)))
    return out


def _image_maps(i: Instance) -> list[EdgeMapping]:
    """The image-declared game/app forwards: system mappings minus the SSH forward. User-opened
    ports (source='user') stay out — they'd pollute the Connect card / players query."""
    return [m for m in i.edge_mappings if m.target_port != 22 and m.source == "system"]


def connect_info(i: Instance) -> dict | None:
    """Raw-port connection details for game/app servers: the public edge endpoints their
    forwarded ports land on, plus the image's usage guidance ({endpoint} -> first endpoint)."""
    game_maps = _image_maps(i)
    if not game_maps:
        return None
    s = get_settings()
    # the wildcard *.<base domain> resolves to the edge and forwards are per-port, so the
    # server's own name works for raw-port connects too — friendlier than the bare edge host
    host = i.hostname or s.EDGE_HOST
    endpoints = [
        {"proto": m.protocol, "endpoint": f"{host}:{m.public_port}", "internal_port": m.target_port}
        for m in sorted(game_maps, key=lambda m: m.public_port)
    ]
    # a Minecraft (Java) server with its SRV record in place is reachable by name alone;
    # the port form keeps working and stays listed for clients that ignore SRV
    if i.srv_record_id and i.hostname and endpoints[0]["internal_port"] == MINECRAFT_PORT:
        endpoints[0] = {**endpoints[0], "endpoint": i.hostname, "port_endpoint": endpoints[0]["endpoint"]}
    guidance = i.image.guidance
    if guidance:
        guidance = guidance.replace("{endpoint}", endpoints[0]["endpoint"])
    # live player count (cheap: gamequery caches per endpoint for 30s, misses included)
    players = None
    if i.status == states.RUNNING:
        qm = _players_query_map(i.image.slug, game_maps)
        players = gamequery.players_for_slug(i.image.slug, host, qm.public_port)
    # seconds left in the estimated first-boot install window (0 once it should be ready)
    install_secs_left = 0
    if i.image.lgsm_game and i.created_at:
        mins = GAME_INSTALL_MINUTES.get(i.image.slug, DEFAULT_INSTALL_MINUTES)
        created = i.created_at if i.created_at.tzinfo else i.created_at.replace(tzinfo=UTC)  # sqlite: naive
        elapsed = (utcnow() - created).total_seconds()
        install_secs_left = max(0, int(mins * 60 - elapsed))
    return {
        "endpoints": endpoints,
        "guidance": guidance,
        "game": i.image.lgsm_game or None,
        "install_secs_left": install_secs_left,
        "players": players,
    }


# A2S games that answer status queries on a port other than the join port
_QUERY_TARGET_PORT = {"valheim": 2457}


def _players_query_map(slug: str, game_maps: list) -> EdgeMapping:
    want = _QUERY_TARGET_PORT.get(slug)
    if want:
        for m in game_maps:
            if m.target_port == want:
                return m
    return min(game_maps, key=lambda m: m.public_port)


def deploy_info(i: Instance) -> dict | None:
    """Push-to-deploy git remote, only for servers built from the deploy image."""
    if i.image.slug != DEPLOY_IMAGE_SLUG:
        return None
    port = _ssh_port(i)
    if not port:
        return None
    s = get_settings()
    remote = f"ssh://{s.SSH_LOGIN_USER}@{s.EDGE_HOST}:{port}/srv/site.git"
    return {
        "git_remote": remote,
        "commands": [f"git remote add warpyard {remote}", "git push warpyard main"],
    }


def autosleep_json(i: Instance) -> dict:
    return {
        "enabled": (i.autosleep_days or 0) > 0,
        "days": i.autosleep_days or 0,
        "slept_at": i.slept_at.isoformat() if i.slept_at else None,
    }


def server_json(i: Instance) -> dict:
    s = get_settings()
    port = _ssh_port(i)
    return {
        "id": i.id,
        "name": i.label,
        "status": i.status,
        "hostname": i.hostname,
        "url": f"https://{i.hostname}" if i.hostname else None,
        "ssh": f"ssh -p {port} {s.SSH_LOGIN_USER}@{s.EDGE_HOST}" if port else None,
        "ssh_jump": ssh_jump(i),  # the same server by name, through the gateway (no port)
        "plan": i.plan.slug,
        "image": i.image.slug,
        "virt": i.virt,  # qemu (full VM) | lxc (container)
        "specs": {"vcpus": i.plan.vcpus, "memory_mb": i.plan.memory_mb, "disk_gb": i.plan.disk_gb},
        "private_ip": i.ip.address if i.ip else None,
        "domains": [domain_json(r) for r in i.http_routes if r.kind == "custom"],
        # an older self-terminating server needs `setup.sh domains` run once before its custom
        # domains get HTTPS (newer ones pick them up by themselves within two minutes)
        "domains_need_update": domains_need_update(i),
        "ports": [
            port_json(m, i.hostname or s.EDGE_HOST) for m in sorted(i.edge_mappings, key=lambda m: m.public_port)
        ],
        "deploy": deploy_info(i),
        "connect": connect_info(i),
        "image_guidance": i.image.guidance,  # usage note for app images without forwarded ports (e.g. Docker)
        "backups": {
            "enabled": i.backups_enabled,
            "last_backup_at": i.last_backup_at.isoformat() if i.last_backup_at else None,
        },
        "nightly_restart": {"enabled": i.restart_enabled, "at": i.restart_at},
        "auto_snapshots": i.auto_snapshots,
        "autosleep": autosleep_json(i),
        "previews_enabled": i.previews_enabled,
        "monitoring": bool(i.poppaping_monitor_id),
        # this calendar month (UTC), in + out, against the plan's monthly allowance (docs/USAGE.md)
        "transfer": usage.transfer_json(i),
        "tls_passthrough": i.tls_passthrough,
        "encrypted": i.encrypted,
        # delete protection: while true, destroy and rebuild answer 409 (set_protection turns it off)
        "protected": i.protected,
        "notes": i.notes or "",
        "tags": list(i.tags or []),
        "created_at": i.created_at.isoformat() if i.created_at else None,
    }


def name_taken(db: Session, name: str) -> bool:
    """True when <name>.<base domain> already belongs to something: a live server, a route,
    a tunnel or a static site. One namespace — every kind of thing with a platform hostname checks here."""
    hostname = f"{name}.{get_settings().BASE_DOMAIN}"
    return bool(
        db.scalar(select(Instance.id).where(Instance.label == name, Instance.status.notin_(states.TERMINAL_STATES)))
        or db.scalar(select(HttpRoute.id).where(HttpRoute.hostname == hostname))
        or db.scalar(select(Tunnel.id).where(Tunnel.name == name))
        or db.scalar(select(StaticSite.id).where(StaticSite.name == name))
    )


def live_servers(db: Session, user: User) -> list[Instance]:
    return db.scalars(
        select(Instance)
        .where(Instance.user_id == user.id, Instance.status.notin_(states.TERMINAL_STATES))
        .order_by(Instance.id)
    ).all()


# ── account activity (the member's own audit trail, read from the append-only events table) ──
# What each recorded action reads as. Anything not listed shows its raw action name.
ACTIVITY_LABELS: dict[str, str] = {
    "auth.login": "Signed in",
    "auth.login_failed": "Sign-in failed",
    "auth.password": "Password changed",
    "auth.password_reset": "Password reset by email",
    "auth.2fa.challenge": "Password accepted, second step pending",
    "auth.2fa.enable": "Two-factor turned on",
    "auth.2fa.disable": "Two-factor turned off",
    "api_key.create": "API key created",
    "api_key.revoke": "API key revoked",
    "ssh_key.add": "SSH key added",
    "ssh_key.remove": "SSH key removed",
    "instance.create": "Server created",
    "instance.destroy": "Server deleted",
    "instance.rebuild": "Server rebuilt",
    "instance.resize": "Server resized",
    "instance.start": "Server started",
    "instance.stop": "Server stopped",
    "instance.reboot": "Server rebooted",
    "instance.rollback": "Snapshot rolled back",
    "instance.restore_backup": "Backup restored",
    "instance.snapshot": "Snapshot taken",
    "instance.backup": "Backup started",
    "instance.protection": "Delete protection changed",
    "image.save": "Image saved",
    "image.delete": "Image deleted",
    "site.create": "Site published",
    "site.update": "Site updated",
    "site.rollback": "Site rolled back",
    "site.delete": "Site deleted",
    "tunnel.create": "Tunnel created",
    "tunnel.delete": "Tunnel deleted",
    "port.access": "Firewall rule changed",
    "ai_key.enable": "AI key created",
    "ai_key.rotate": "AI key rotated",
    "ai_key.disable": "AI key removed",
    "auth.2fa.recovery_regen": "Recovery codes regenerated",
    "auth.lockout": "Sign-in locked after failed attempts",
    "instance.sleep": "Server put to sleep",
    "instance.wake": "Server woken",
    "instance.suspend": "Server suspended",
    "instance.unsuspend": "Server unsuspended",
    "instance.autosleep_set": "Auto-sleep changed",
    "instance.backups_toggle": "Backups switched",
    "instance.auto_restart": "Nightly restart",
    "instance.auto_snapshot": "Automatic snapshot",
    "instance.await_ready": "Server became ready",
    "instance.nic_rate": "Network rate changed",
    "guest.disk-full": "Disk almost full",
    "reconciler.power-drift": "Power state corrected",
    "domain.add": "Domain added",
    "domain.remove": "Domain removed",
    "usage.transfer-80": "Transfer reached 80%",
    "usage.transfer-100": "Transfer reached 100%",
    "admin.platform.update": "Platform settings changed",
    "admin.user.update": "Member updated",
    "admin.user.suspend": "Member suspended",
    "admin.user.unsuspend": "Member unsuspended",
    "admin.user.unlock": "Member unlocked",
    "admin.user.reset_2fa": "Member's two-factor reset",
    "maintenance.schedule": "Maintenance scheduled",
    "maintenance.cancel": "Maintenance cancelled",
    "maintenance.start": "Maintenance started",
    "maintenance.end": "Maintenance ended",
}


def activity_label(action: str) -> str:
    """The plain-words name of an event; an action nobody has named yet reads as its own words."""
    return ACTIVITY_LABELS.get(action) or action.replace(".", " ").replace("_", " ").replace("-", " ").capitalize()


# the only detail fields the activity view passes on (names and switches; never tokens)
_ACTIVITY_DETAIL = ("name", "scope", "enabled", "via")
ACTIVITY_MAX = 200


def _clean_ip(value: str) -> str:
    """The address in canonical form, or '' when it is not an address. What gets stored is
    later read back by people and by AI clients, so free text never goes in."""
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return ""


def note_account_event(
    db: Session, user: User | None, action: str, *, ip: str = "", status: str = "succeeded", **detail
) -> None:
    """Record an account-level event (a sign-in, a key created) for the member's own activity
    log. Best effort: it runs inside sign-in, so a failed write of the event is logged and
    dropped, inside a savepoint, and the caller's own work is untouched. The caller commits.
    Nothing is written while the feature is off."""
    if user is None or not settings_store.feature("account_activity", db):
        return
    uid = user.id
    # The caller's own pending changes are flushed first, outside the guard: if they are going
    # to fail they fail as they always did, rather than being mistaken for a lost audit line.
    db.flush()
    ip = _clean_ip(ip)
    if ip:
        detail["ip"] = ip
    try:
        with db.begin_nested():
            db.add(Event(user_id=uid, action=action, status=status, detail=detail))
            db.flush()
    except Exception:  # noqa: BLE001 — an audit line must never break a sign-in
        log.warning("account event %s for user %s was not recorded", action, uid, exc_info=True)


ACTIVITY_KINDS = ("all", "signins", "other")


def account_activity(
    db: Session, user: User, limit: int = 50, kind: str = "all", before: int | None = None
) -> list[dict]:
    """The caller's own recent account events, newest first. Only ever their own.
    `kind`: "signins" = sign-in and credential events (auth.*) on their own, so that a burst
    of other activity can never push a sign-in out of view; "other" = everything else; "all".
    `before`: an event id from an earlier page, to read further back."""
    if not settings_store.feature("account_activity", db):
        raise ServiceError(404, "The activity log isn't available on this platform.")
    if kind not in ACTIVITY_KINDS:
        raise ServiceError(422, f"kind must be one of: {', '.join(ACTIVITY_KINDS)}.")
    try:
        limit = max(1, min(int(limit), ACTIVITY_MAX))
    except (TypeError, ValueError):
        limit = 50
    q = select(Event).where(Event.user_id == user.id)
    if kind == "signins":
        q = q.where(Event.action.like("auth.%"))
    elif kind == "other":
        q = q.where(Event.action.not_like("auth.%"))
    if before:
        q = q.where(Event.id < int(before))
    rows = db.scalars(q.order_by(Event.id.desc()).limit(limit)).all()
    ids = {e.instance_id for e in rows if e.instance_id}
    names = (
        dict(
            db.execute(
                select(Instance.id, Instance.label).where(Instance.id.in_(ids), Instance.user_id == user.id)
            ).all()
        )
        if ids
        else {}
    )
    out = []
    for e in rows:
        d = e.detail or {}
        out.append(
            {
                "id": e.id,
                "at": e.created_at.isoformat() if e.created_at else None,
                "action": e.action,
                "what": activity_label(e.action),
                "status": e.status,
                "server": names.get(e.instance_id),
                "ip": _clean_ip(str(d.get("ip") or "")) or None,
                "detail": {k: d[k] for k in _ACTIVITY_DETAIL if k in d},
            }
        )
    return out


def account_info(db: Session, user: User) -> dict:
    return {
        "email": user.email,
        "server_limit": user.max_instances,
        "servers_in_use": len(live_servers(db, user)),
        "private_network": user.private_network,
    }


def list_plans(db: Session) -> list[dict]:
    plans = db.scalars(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price_cents)).all()
    return [
        {
            "slug": p.slug,
            "name": p.name,
            "vcpus": p.vcpus,
            "memory_mb": p.memory_mb,
            "disk_gb": p.disk_gb,
        }
        for p in plans
    ]


def image_json(im: Image) -> dict:
    out = {
        "slug": im.slug,
        "name": im.name,
        "category": im.category,
        "virt": im.virt,  # qemu (full VM) | lxc (container)
        "default_plan": im.default_plan or None,
        "blurb": im.blurb or None,
        "min_disk_gb": im.min_disk_gb,
        "private": im.owner_id is not None,
    }
    if im.owner_id is not None:
        # only ever serialized for the owner (see list_images) — "you" is literal
        out["owner"] = "you"
        out["status"] = im.status  # building | active | error
        out["source_server_id"] = im.source_instance_id
        out["error"] = im.error
        out["created_at"] = im.created_at.isoformat() if im.created_at else None
    return out


def list_images(db: Session, user: User | None = None) -> list[dict]:
    """Platform images, plus — when a user is given — that user's own private images (every
    non-retired one, with `status`, so a save in flight or a failed one is visible). Nobody
    else's private images ever appear, in any state."""
    images = list(db.scalars(select(Image).where(Image.status == "active", Image.owner_id.is_(None))).all())
    if user is not None:
        images += list_private_images(db, user)
    return [image_json(im) for im in images]


def list_servers(db: Session, user: User, tag: str | None = None) -> list[dict]:
    """The caller's servers; with `tag`, only the ones carrying that tag."""
    tag = (tag or "").strip().lower()
    return [server_json(i) for i in live_servers(db, user) if not tag or tag in (i.tags or [])]


MAX_TAGS, MAX_NOTES = 8, 2000
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")


def parse_tags(value) -> list[str]:
    """Tags from a list, or from one string split on commas and spaces. Lowercased, duplicates
    dropped, order kept. Raises ServiceError(422) on a bad tag or too many."""
    if value is None:
        return []
    items = re.split(r"[,\s]+", value) if isinstance(value, str) else list(value)
    out: list[str] = []
    for raw in items:
        tag = str(raw).strip().lower()
        if not tag or tag in out:
            continue
        if not TAG_RE.match(tag):
            raise ServiceError(422, f"'{tag[:40]}' isn't a valid tag: lowercase letters, digits and hyphens, up to 24.")
        out.append(tag)
    if len(out) > MAX_TAGS:
        raise ServiceError(422, f"At most {MAX_TAGS} tags per server.")
    return out


def set_metadata(db: Session, user: User, server_id: int, notes: str | None = None, tags=None) -> dict:
    """Set a server's notes and/or tags (the owner's own bookkeeping; nothing reads them but
    the owner). None leaves a field as it is; an empty string or list clears it."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if not settings_store.feature("notes_tags", db):
        raise ServiceError(404, "Notes and tags aren't available on this platform.")
    if notes is not None:
        notes = str(notes).strip()
        if len(notes) > MAX_NOTES:
            raise ServiceError(422, f"Notes can be up to {MAX_NOTES} characters.")
        i.notes = notes or None
    if tags is not None:
        i.tags = parse_tags(tags)
    db.commit()
    return {"server_id": i.id, "notes": i.notes or "", "tags": list(i.tags or [])}


def _owned_live(db: Session, user: User, server_id: int) -> Instance:
    i = db.get(Instance, server_id)
    if not i or i.user_id != user.id or i.status in states.TERMINAL_STATES:
        raise ServiceError(404, "No such server.")
    return i


def get_server(db: Session, user: User, server_id: int) -> dict:
    return server_json(_owned_live(db, user, server_id))


def create_server(
    db: Session,
    user: User,
    name: str,
    plan_slug: str,
    image_slug: str,
    tls_passthrough: bool | None = None,
    encrypted: bool = False,
    user_data: str | None = None,
) -> dict:
    require_writable(db)
    name = (name or "").strip().lower()
    if not re.match(LABEL_RE, name):
        raise ServiceError(422, "Name must be lowercase letters, digits and hyphens (max 63).")
    if "--" in name:
        # '--' is the branch-preview hostname separator (<slug>--<name>): a name containing
        # it would collide with the preview pattern of another server — and its own
        # production hostname would be swallowed by the preview matcher on the VM
        raise ServiceError(422, "Name can't contain '--' (reserved for branch-preview URLs).")
    if name in get_settings().reserved_labels():
        # would shadow a platform host on the edge (config.RESERVED_LABELS)
        raise ServiceError(422, "That name is reserved.")
    plan = db.scalar(select(Plan).where(Plan.slug == plan_slug, Plan.is_active.is_(True)))
    image = db.scalar(select(Image).where(Image.slug == image_slug, Image.status == "active"))
    # a private image is invisible to everyone but its owner — same error as a bad slug so
    # existence isn't leaked
    if not plan or not image or (image.owner_id is not None and image.owner_id != user.id):
        raise ServiceError(422, "Unknown plan or image (see list_plans / list_images).")
    if image.virt == "lxc" and not image.ostemplate:
        raise ServiceError(422, "This container image isn't fully set up yet — pick another image.")
    if plan.disk_gb < image.min_disk_gb:
        # provisioning only ever GROWS the template disk to the plan size (never shrinks), so
        # the plan must fit the image — matters for saved images, which carry the source's disk
        raise ServiceError(422, f"This image needs at least {image.min_disk_gb} GB of disk — pick a bigger plan.")
    # the name maps to <name>.<base domain>, which must be free — check up front so the
    # user gets a clear error instead of the provision job dying on the unique constraint
    hostname = f"{name}.{get_settings().BASE_DOMAIN}"
    if name_taken(db, name):
        raise ServiceError(422, f"The name '{name}' is taken — {hostname} is already in use.")
    live = live_servers(db, user)
    if len(live) >= user.max_instances:
        raise ServiceError(422, f"Server limit reached ({user.max_instances}).")
    if (
        sum(x.plan.vcpus for x in live) + plan.vcpus > user.max_vcpus
        or sum(x.plan.disk_gb for x in live) + plan.disk_gb > user.max_disk_gb
    ):
        raise ServiceError(422, "vCPU or disk quota would be exceeded.")
    # host admission: the node must be able to honour every committed plan plus this one
    if not capacity.fits(db, plan):
        raise capacity_error()
    # End-to-end TLS: caller's choice, defaulting to on for web-serving images (os/app) and off
    # for games (which don't serve web). At-rest encryption is opt-in (off) — it needs a slower
    # full clone. Both are surfaced as toggles on the create form. Containers never do TLS
    # passthrough (no cloud-init to install it) — reject an explicit request instead of
    # silently ignoring it.
    if not virt_supports(image.virt, "tls_passthrough"):
        if tls_passthrough:
            raise ServiceError(422, "Containers don't support end-to-end TLS — the edge terminates HTTPS for them.")
        passthrough = False
    else:
        passthrough = tls_passthrough if tls_passthrough is not None else image.category in ("os", "app")
    # Optional cloud-config: validated here (YAML mapping, size, platform-owned keys) so the
    # user sees the problem now rather than a dead provision job. Containers have no
    # cloud-init — reject rather than silently drop it.
    if user_data and user_data.strip() and not virt_supports(image.virt, "user_data"):
        raise ServiceError(
            422,
            "Containers don't support cloud-config (they have no cloud-init). Pick a server image, or leave cloud-config empty.",
        )
    try:
        cloud_config = cloudconfig.validate_user_data(user_data)
    except cloudconfig.CloudConfigError as e:
        raise ServiceError(422, f"Cloud-config {e}.") from e
    _throttle_mutation(db, user)
    i = Instance(
        user_id=user.id,
        plan_id=plan.id,
        image_id=image.id,
        label=name,
        virt=image.virt,
        tls_passthrough=passthrough,
        encrypted=encrypted,
        user_data=cloud_config,
        # deploy-image servers ship with v2 baked in, so previews work out of the box;
        # everything else opts in from the Add-ons tab after installing push-to-deploy
        previews_enabled=image.slug == DEPLOY_IMAGE_SLUG,
    )
    db.add(i)
    db.flush()
    db.add(Event(user_id=user.id, instance_id=i.id, action="instance.create", status="started", detail={"via": "api"}))
    queue.enqueue(db, "instance.create", instance_id=i.id)
    db.commit()
    return server_json(i)


def protection_refusal(i: Instance, verb: str) -> str | None:
    """Why `verb` can't run on this server because of delete protection, or None when it can.
    One sentence, shown as is by the console, the API and MCP."""
    if i.protected and verb in queue.PROTECTED_JOB_TYPES:
        what = "deleted" if verb == "instance.destroy" else "rebuilt"
        return f"{i.label} has delete protection on, so it can't be {what}. Turn the protection off first."
    return None


def set_protection(db: Session, user: User, server_id: int, enabled: bool) -> dict:
    """Lock (or unlock) a server against delete and rebuild. Locking needs the feature to be
    on; unlocking always works, so a lock can never be left stuck by turning the feature off."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    enabled = bool(enabled)
    if enabled and not settings_store.feature("delete_protection", db):
        raise ServiceError(404, "Delete protection isn't available on this platform.")
    if i.protected != enabled:
        i.protected = enabled
        db.add(
            Event(
                user_id=user.id,
                instance_id=i.id,
                action="instance.protection",
                status="succeeded",
                detail={"enabled": enabled},
            )
        )
        db.commit()
    return {"server_id": i.id, "protected": i.protected}


def server_action(db: Session, user: User, server_id: int, action: str) -> dict:
    if action not in ACTIONS:
        raise ServiceError(404, f"Unknown action. One of: {', '.join(sorted(ACTIONS))}.")
    require_writable(db)
    i = _owned_live(db, user, server_id)
    verb = f"instance.{action}"
    refusal = protection_refusal(i, verb)
    if refusal:
        raise ServiceError(409, refusal)
    if not states.can_enqueue(verb, i.status):
        raise ServiceError(409, f"Can't {action} a server that's {i.status}.")
    _throttle_mutation(db, user)
    try:
        queue.enqueue(db, verb, instance_id=i.id)
    except queue.JobConflict as e:
        raise ServiceError(409, str(e)) from e
    db.add(Event(user_id=user.id, instance_id=i.id, action=verb, status="started", detail={"via": "api"}))
    db.commit()
    return {"status": "accepted", "action": action, "server_id": i.id}


def resize_fits(db: Session, i: Instance, new_plan: Plan) -> bool:
    """Host admission for a resize: only an upsize (more vCPU, RAM or disk) needs room, and the
    server's current plan is released by the same move so it doesn't count against it."""
    if new_plan.vcpus <= i.plan.vcpus and new_plan.memory_mb <= i.plan.memory_mb and new_plan.disk_gb <= i.plan.disk_gb:
        return True
    return capacity.fits(db, new_plan, exclude_instance_id=i.id)


def resize_server(db: Session, user: User, server_id: int, plan_slug: str) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    new_plan = db.scalar(select(Plan).where(Plan.slug == plan_slug, Plan.is_active.is_(True)))
    if not new_plan or new_plan.id == i.plan_id:
        raise ServiceError(422, "Pick a different, valid plan.")
    if new_plan.disk_gb < i.plan.disk_gb:
        raise ServiceError(422, "Disk can only grow, not shrink.")
    if not states.can_enqueue("instance.resize", i.status):
        raise ServiceError(409, f"Can't resize a server that's {i.status}.")
    if not resize_fits(db, i, new_plan):
        raise capacity_error()
    _throttle_mutation(db, user)
    try:
        queue.enqueue(db, "instance.resize", instance_id=i.id, payload={"plan_id": new_plan.id})
    except queue.JobConflict as e:
        raise ServiceError(409, str(e)) from e
    db.add(
        Event(
            user_id=user.id,
            instance_id=i.id,
            action="instance.resize",
            status="started",
            detail={"via": "api", "to": new_plan.slug},
        )
    )
    db.commit()
    return {"status": "accepted", "server_id": i.id, "plan": new_plan.slug}


# ── backups (nightly vzdump to PBS + on-demand; retention is a PBS-side prune job) ──
def _backup_json(v: dict) -> dict:
    from datetime import datetime

    verify = (v.get("verification") or {}).get("state")  # ok | failed | None (not yet verified)
    return {
        "id": v["volid"],
        "created_at": datetime.fromtimestamp(v["ctime"], tz=UTC).isoformat() if v.get("ctime") else None,
        "size_gb": round(v.get("size", 0) / 1024**3, 2),
        "verified": verify,
    }


def list_backups(db: Session, user: User, server_id: int) -> list[dict]:
    from app.proxmox import ProxmoxClient, ProxmoxError

    i = _owned_live(db, user, server_id)
    if not i.vmid:
        return []
    try:
        vols = ProxmoxClient("backup").list_backups(i.vmid, get_settings().BACKUP_STORAGE)
    except ProxmoxError as e:
        raise ServiceError(502, "Backup storage is unreachable right now — try again shortly.") from e
    # vmids are reused: anything older than this server belongs to a previous tenant (forget
    # on destroy is best-effort) and must never be listed or restorable here
    born = i.created_at if i.created_at.tzinfo else i.created_at.replace(tzinfo=UTC)
    vols = [v for v in vols if v.get("ctime") and v["ctime"] >= born.timestamp()]
    return sorted((_backup_json(v) for v in vols), key=lambda b: b["created_at"] or "", reverse=True)


def set_backups(db: Session, user: User, server_id: int, enabled: bool) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    i.backups_enabled = bool(enabled)
    db.add(
        Event(
            user_id=user.id,
            instance_id=i.id,
            action="instance.backups_toggle",
            status="succeeded",
            detail={"enabled": i.backups_enabled},
        )
    )
    db.commit()
    return {"server_id": i.id, "backups_enabled": i.backups_enabled}


def backup_now(db: Session, user: User, server_id: int) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if not states.can_enqueue("instance.backup", i.status):
        raise ServiceError(409, f"Can't back up a server that's {i.status}.")
    try:
        queue.enqueue(db, "instance.backup", instance_id=i.id)
    except queue.JobConflict as e:
        raise ServiceError(409, str(e)) from e
    db.add(Event(user_id=user.id, instance_id=i.id, action="instance.backup", status="started", detail={"via": "api"}))
    db.commit()
    return {"status": "accepted", "server_id": i.id}


def restore_backup(db: Session, user: User, server_id: int, backup_id: str) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if not states.can_enqueue("instance.restore_backup", i.status):
        raise ServiceError(409, f"Can't restore a server that's {i.status}.")
    # the volid must be one of THIS server's backups — never trust a raw volid from a client
    if backup_id not in {b["id"] for b in list_backups(db, user, server_id)}:
        raise ServiceError(404, "No such backup on this server.")
    _throttle_mutation(db, user)
    try:
        queue.enqueue(db, "instance.restore_backup", instance_id=i.id, payload={"volid": backup_id})
    except queue.JobConflict as e:
        raise ServiceError(409, str(e)) from e
    db.add(
        Event(
            user_id=user.id,
            instance_id=i.id,
            action="instance.restore_backup",
            status="started",
            detail={"via": "api", "volid": backup_id},
        )
    )
    db.commit()
    return {"status": "accepted", "server_id": i.id, "backup_id": backup_id}


def schedule_due_backups(db: Session) -> int:
    """Enqueue the nightly backup for every backups-enabled server that hasn't had one in
    the last ~20h. Called periodically by the worker; only acts during the configured UTC
    hour so backups land in the quiet window (PBS prune/GC/verify are scheduled after)."""
    from datetime import timedelta

    if utcnow().hour != get_settings().BACKUP_HOUR_UTC:
        return 0
    cutoff = utcnow() - timedelta(hours=20)
    due = db.scalars(
        select(Instance).where(
            Instance.backups_enabled.is_(True),
            Instance.status.in_(tuple(states.VERB_FROM_STATES["instance.backup"])),
            Instance.vmid.isnot(None),
            (Instance.last_backup_at.is_(None)) | (Instance.last_backup_at < cutoff),
        )
    ).all()
    n = 0
    for i in due:
        try:
            queue.enqueue(db, "instance.backup", instance_id=i.id)
            db.add(
                Event(
                    user_id=i.user_id,
                    instance_id=i.id,
                    action="instance.backup",
                    status="started",
                    detail={"via": "schedule"},
                )
            )
            n += 1
        except queue.JobConflict:
            continue  # busy with another job; tomorrow's run (or the 20h window) catches it
    if n:
        db.commit()
    return n


def schedule_due_restarts(db: Session) -> int:
    """Enqueue the opted-in nightly reboot — but never while anyone is playing:
    an occupied game server simply stays due and restarts as soon as it empties (the
    player query is cached ~30s and the worker re-checks every tick). A failed or
    unsupported player query must not wedge the schedule, so None proceeds.

    Due = past today's restart_at (UTC) and not yet fired since that moment. Anchoring
    to the scheduled time (rather than a rolling cooldown since the last fire) keeps
    the reboot at the same wall-clock time every day instead of drifting earlier."""
    now = utcnow()
    due = db.scalars(
        select(Instance).where(
            Instance.restart_enabled.is_(True),
            Instance.restart_at.isnot(None),
            Instance.status == states.RUNNING,
        )
    ).all()
    n = 0
    for i in due:
        try:
            hh, mm = (int(p) for p in i.restart_at.split(":"))
            sched_today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        except (ValueError, AttributeError):
            continue  # a malformed schedule must never break the worker tick
        last = i.last_auto_restart_at
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=UTC)  # sqlite round-trips naive
        if now < sched_today or (last is not None and last >= sched_today):
            continue
        if not states.can_enqueue("instance.reboot", i.status):
            continue
        game_maps = _image_maps(i)
        if game_maps:
            host = i.hostname or get_settings().EDGE_HOST
            qm = _players_query_map(i.image.slug, game_maps)
            players = gamequery.players_for_slug(i.image.slug, host, qm.public_port)
            if players and players.get("online", 0) > 0:
                continue  # hold while occupied; stays due for the next tick
        try:
            # via=schedule: the reboot handler takes the pre-restart safety snapshot only for
            # the scheduled path (docs/SNAPSHOTS.md), never for a user-clicked reboot
            queue.enqueue(db, "instance.reboot", instance_id=i.id, payload={"via": "schedule"})
        except queue.JobConflict:
            continue  # something else is already happening to it
        i.last_auto_restart_at = now
        db.add(
            Event(
                user_id=i.user_id,
                instance_id=i.id,
                action="instance.auto_restart",
                status="started",
                detail={"via": "schedule", "at": i.restart_at},
            )
        )
        n += 1
    if n:
        db.commit()
    return n


# ── snapshots (local ZFS point-in-time; create/delete are synchronous, rollback is a job) ──
# Automatic safety snapshots the worker takes before disruptive actions are named
# wy-auto-<action>-<YYYYmmdd-HHMM>. User snapshots always start with "snap" (see
# _snapshot_name), so the prefix alone tells them apart (docs/SNAPSHOTS.md).
AUTO_SNAPSHOT_PREFIX = "wy-auto-"


def is_auto_snapshot(name: str | None) -> bool:
    return bool(name) and name.startswith(AUTO_SNAPSHOT_PREFIX)


def snapshot_time(snap: dict) -> float:
    """Creation time (epoch) of a PVE snapshot row, for ordering. PVE reports snaptime; fall
    back to the stamp baked into an automatic snapshot's name, else 0 (oldest)."""
    if snap.get("snaptime"):
        return float(snap["snaptime"])
    m = re.search(r"(\d{8}-\d{4})$", snap.get("name") or "")
    if m:
        return datetime.strptime(m.group(1), "%Y%m%d-%H%M").replace(tzinfo=UTC).timestamp()
    return 0.0


def _snapshot_name(name: str) -> str:
    # PVE snapshot names: letters/digits/_/-, must start with a letter
    return "snap" + "".join(c if (c.isalnum() or c == "-") else "-" for c in (name or "").strip().lower())[:36]


def _raw_snapshots(i: Instance) -> list[dict]:
    """This server's PVE snapshot rows (the synthetic 'current' entry dropped)."""
    from app.proxmox import ProxmoxClient, ProxmoxError

    if not i.vmid:
        return []
    try:
        snaps = ProxmoxClient("config").list_snapshots(i.vmid, vt=i.virt)
    except ProxmoxError as e:
        raise ServiceError(502, "Snapshots are unreachable right now — try again shortly.") from e
    return [s for s in snaps if s.get("name") != "current"]


def list_snapshots(db: Session, user: User, server_id: int) -> list[dict]:
    i = _owned_live(db, user, server_id)
    return [
        {"name": s["name"], "description": s.get("description", ""), "auto": is_auto_snapshot(s["name"])}
        for s in _raw_snapshots(i)
    ]


def create_snapshot(db: Session, user: User, server_id: int, name: str = "") -> dict:
    from app.proxmox import ProxmoxClient, ProxmoxError

    require_writable(db)
    i = _owned_live(db, user, server_id)
    if not i.vmid:
        raise ServiceError(409, "The server isn't provisioned yet.")
    safe = _snapshot_name(name)
    try:
        ProxmoxClient("config").snapshot(i.vmid, safe, description="via Warpyard", vt=i.virt)
    except ProxmoxError as e:
        raise ServiceError(502, "Couldn't take the snapshot — try again shortly.") from e
    db.add(
        Event(
            user_id=user.id,
            instance_id=i.id,
            action="instance.snapshot",
            status="succeeded",
            detail={"snapshot": safe},
        )
    )
    db.commit()
    return {"server_id": i.id, "snapshot": safe}


def delete_snapshot(db: Session, user: User, server_id: int, name: str) -> dict:
    from app.proxmox import ProxmoxClient, ProxmoxError

    require_writable(db)
    i = _owned_live(db, user, server_id)
    # the name must be one of THIS server's snapshots — never pass a raw client string to PVE
    if name not in {s["name"] for s in list_snapshots(db, user, server_id)}:
        raise ServiceError(404, "No such snapshot on this server.")
    try:
        ProxmoxClient("config").delete_snapshot(i.vmid, name, vt=i.virt)
    except ProxmoxError as e:
        raise ServiceError(502, "Couldn't delete the snapshot — try again shortly.") from e
    return {"server_id": i.id, "deleted": name}


def rollback_snapshot(db: Session, user: User, server_id: int, name: str) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    snaps = {s["name"]: s for s in _raw_snapshots(i)}
    if name not in snaps:
        raise ServiceError(404, "No such snapshot on this server.")
    if not states.can_enqueue("instance.rollback", i.status):
        raise ServiceError(409, f"Can't roll back a server that's {i.status}.")
    # ZFS can only roll back to the newest snapshot (PVE: "is not most recent snapshot"). The
    # worker removes OUR newer automatic snapshots on the way; the user's own newer ones are
    # theirs to delete, so refuse up front instead of failing the job mid-flight.
    target_t = snapshot_time(snaps[name])
    newer = sorted(n for n, s in snaps.items() if not is_auto_snapshot(n) and snapshot_time(s) > target_t)
    if newer:
        raise ServiceError(409, f"Delete the newer snapshot(s) first: {', '.join(newer)}.")
    _throttle_mutation(db, user)
    try:
        queue.enqueue(db, "instance.rollback", instance_id=i.id, payload={"snapshot": name})
    except queue.JobConflict as e:
        raise ServiceError(409, str(e)) from e
    db.add(
        Event(
            user_id=user.id,
            instance_id=i.id,
            action="instance.rollback",
            status="started",
            detail={"snapshot": name},
        )
    )
    db.commit()
    return {"status": "accepted", "server_id": i.id, "snapshot": name}


# ── private images ("save server as image": a full copy of a server's disk, kept as a
# template only its owner can create new servers from) ──────────────────────────────
IMAGE_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")  # DNS label, ≤ 32 chars
IMAGE_LIVE_STATUSES = ("building", "active", "error")  # everything but retired


def _private_slug(user: User, name: str) -> str:
    return f"u{user.id}-{name}"


def list_private_images(db: Session, user: User) -> list[Image]:
    return db.scalars(
        select(Image).where(Image.owner_id == user.id, Image.status.in_(IMAGE_LIVE_STATUSES)).order_by(Image.id)
    ).all()


def _owned_image(db: Session, user: User, slug: str) -> Image:
    im = db.scalar(select(Image).where(Image.slug == slug, Image.owner_id == user.id))
    if not im or im.status not in IMAGE_LIVE_STATUSES:
        raise ServiceError(404, "No such image.")
    return im


def save_server_image(db: Session, user: User, server_id: int, name: str) -> dict:
    """Turn a server into a private image (asynchronous): the job snapshots the server, full-
    clones the disk to a new template on the tenant storage and converts it. The server keeps
    running. The image is `building` until then, `active` when usable, `error` if it failed."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    name = (name or "").strip().lower()
    if not IMAGE_NAME_RE.match(name):
        raise ServiceError(422, "Image name must be lowercase letters, digits and hyphens (max 32).")
    if not virt_supports(i.virt, "save_image"):
        raise ServiceError(422, "Containers can't be saved as custom images yet. This works for servers.")
    if not i.vmid:
        raise ServiceError(409, "The server isn't provisioned yet.")
    if not states.can_enqueue("image.save", i.status):
        raise ServiceError(409, f"Can't save a server that's {i.status} — it must be running or stopped.")
    mine = list_private_images(db, user)
    cap = get_settings().MAX_PRIVATE_IMAGES
    if len(mine) >= cap:
        raise ServiceError(422, f"Image limit reached ({cap}). Delete one to save another.")
    slug = _private_slug(user, name)
    if db.scalar(select(Image.id).where(Image.slug == slug)):
        raise ServiceError(409, f"You already have an image named '{name}'.")
    _throttle_mutation(db, user)
    im = Image(
        slug=slug,
        name=name,
        distro=i.image.distro,
        version=i.image.version,
        template_vmid=0,  # picked by the job
        # the copy IS the source disk, so creating from it needs at least that much
        min_disk_gb=i.plan.disk_gb,
        virt=i.virt,
        status="building",
        category="custom",
        owner_id=user.id,
        source_instance_id=i.id,
        blurb=f"saved from {i.label}",
    )
    db.add(im)
    db.flush()
    try:
        # the job holds the SOURCE's one-active-job slot: nothing may rebuild/destroy/resize it
        # out from under the copy in progress
        queue.enqueue(db, "image.save", instance_id=i.id, payload={"image_id": im.id})
    except queue.JobConflict as e:
        db.rollback()
        raise ServiceError(409, str(e)) from e
    db.add(Event(user_id=user.id, instance_id=i.id, action="image.save", status="started", detail={"image": slug}))
    db.commit()
    return image_json(im)


def delete_image(db: Session, user: User, slug: str) -> dict:
    """Remove a private image: destroys its template on the node, then hard-deletes the row
    (or retires it when a server — even a destroyed one — still references it, for FK
    integrity). Refused while a live server was built from it (its disk is a linked clone)."""
    from app.proxmox import ProxmoxClient, ProxmoxError

    require_writable(db)
    im = _owned_image(db, user, slug)
    if im.status == "building":
        raise ServiceError(409, "That image is still being built — wait for it to finish.")
    users_of = db.scalars(
        select(Instance.label).where(Instance.image_id == im.id, Instance.status.notin_(states.TERMINAL_STATES))
    ).all()
    if users_of:
        raise ServiceError(409, f"Servers still use this image ({', '.join(sorted(users_of))}) — destroy them first.")
    if im.template_vmid:
        px = ProxmoxClient("config")
        try:
            px.wait_task(px.delete(im.template_vmid))
        except ProxmoxError as e:
            from app.jobs.handlers import _guest_gone  # lazy: handlers imports service

            if not _guest_gone(e):
                # e.g. a linked clone the DB doesn't know about still hangs off the base disk
                raise ServiceError(
                    502, "Couldn't remove the image's template from the host — try again shortly."
                ) from e
    referenced = db.scalar(select(Instance.id).where(Instance.image_id == im.id).limit(1)) is not None
    if referenced:
        im.status = "retired"
        im.template_vmid = 0
        im.slug = f"{im.slug}-retired-{im.id}"  # free the name for a future save
    else:
        db.delete(im)
    db.add(Event(user_id=user.id, action="image.delete", status="succeeded", detail={"image": slug}))
    db.commit()
    return {"status": "deleted", "slug": slug}


# ── per-server settings (nightly restart window, snapshots, auto-sleep, previews) ──────────────────
RESTART_AT_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def set_restart_schedule(db: Session, user: User, server_id: int, enabled: bool, at: str | None = None) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if at:
        if not RESTART_AT_RE.match(at):
            raise ServiceError(422, "Time must be HH:MM (24-hour, UTC).")
        i.restart_at = at
    if enabled and not i.restart_at:
        i.restart_at = "09:00"  # sane default: early-morning US
    i.restart_enabled = bool(enabled)
    # count from now: the first reboot happens at the next occurrence of restart_at,
    # never immediately on enabling (or moving) a schedule whose time is already past
    i.last_auto_restart_at = utcnow()
    db.commit()
    return {"server_id": i.id, "nightly_restart": {"enabled": i.restart_enabled, "at": i.restart_at}}


def set_auto_snapshots(db: Session, user: User, server_id: int, enabled: bool) -> dict:
    """Turn the automatic pre-action safety snapshot on or off for this server (on by
    default). Existing wy-auto-* snapshots are left alone — the user can delete them."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    i.auto_snapshots = bool(enabled)
    db.commit()
    return {"server_id": i.id, "auto_snapshots": i.auto_snapshots}


def set_autosleep(db: Session, user: User, server_id: int, days: int | str) -> dict:
    """Sleep after `days` idle days and wake on the first web visit; 0 turns it off. A server
    that is already asleep stays asleep when this is turned off (it still wakes on a visit or a
    start) — nothing is powered on behind the owner's back."""
    from app import autosleep

    require_writable(db)
    i = _owned_live(db, user, server_id)
    n = int(days) if str(days).strip().lstrip("-").isdigit() else -1  # whole days only (no 0.5 -> 0)
    if n != 0 and not autosleep.MIN_DAYS <= n <= autosleep.MAX_DAYS:
        raise ServiceError(422, f"Auto-sleep must be 0 (off) or {autosleep.MIN_DAYS}-{autosleep.MAX_DAYS} days.")
    i.autosleep_days = n
    db.add(
        Event(
            user_id=user.id, instance_id=i.id, action="instance.autosleep_set", status="succeeded", detail={"days": n}
        )
    )
    db.commit()
    return {"server_id": i.id, "autosleep": autosleep_json(i)}


def set_previews(db: Session, user: User, server_id: int, enabled: bool) -> dict:
    """Enable (or disable) branch-preview hostnames (<slug>--<label>) for this server.
    Needs push-to-deploy v2 ON the server (deploy image v2 or the updated add-on) — the
    edge picks the flag up on the next route sync (~15s). Cert issuance stays gated by
    the authorizer's probe, so enabling this on a server without v2 mints nothing."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if i.gated and enabled:
        raise ServiceError(
            422,
            "Branch previews aren't available while access protection is on, because they would bypass it. Turn off access protection first.",
        )
    i.previews_enabled = bool(enabled)
    db.commit()
    return {"server_id": i.id, "previews_enabled": i.previews_enabled}


def set_gate(db: Session, user: User, server_id: int, enabled: bool) -> dict:
    """Require (or stop requiring) a logged-in Warpyard member to reach the server's web
    ingress. Turning it on forces edge-terminated TLS (the edge must see the request to gate
    it), so the change reaches the edge on the next route sync (~15s)."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    i.gated = bool(enabled)
    if i.gated:
        i.previews_enabled = False  # previews are ungated by design — never both
    db.commit()
    return {"server_id": i.id, "gated": i.gated}


# ── monitoring (PoppaPing uptime checks + email alerts, on the user's own account) ──
def _monitor_spec(i: Instance) -> dict:
    """What a PoppaPing monitor for this server should check: A2S games get a real 'game'
    check, TCP games a port check, UDP-only games a TCP check on their SSH forward (proves
    the VM is up), everything else an HTTP check on the site."""
    connect = connect_info(i)
    host = i.hostname
    if connect and connect["endpoints"]:
        slug = i.image.slug
        if slug in ("cs", "cs2", "valheim"):  # PoppaPing's game check speaks A2S
            game_maps = _image_maps(i)
            qm = _players_query_map(slug, game_maps)
            return {"type_": "game", "host": host, "port": qm.public_port}
        tcp = next((e for e in connect["endpoints"] if e["proto"] == "tcp"), None)
        if tcp:
            return {"type_": "tcp", "host": host, "port": int(tcp["endpoint"].rsplit(":", 1)[1])}
        ssh = next((m for m in i.edge_mappings if m.protocol == "tcp" and m.target_port == 22), None)
        if ssh:
            return {"type_": "tcp", "host": get_settings().EDGE_HOST, "port": ssh.public_port}
    return {"type_": "http", "url": f"https://{host}"}


def _attach_monitor(db: Session, user: User, i: Instance) -> None:
    """Adopt or create the PoppaPing monitor for this server, with the owner's email
    attached as the alert channel. Raises PoppaPingError with a user-showable message."""
    name = f"warpyard: {i.label}"
    mid = poppaping.find_monitor(user.poppaping_api_key, name)  # heal a previous half-create
    if not mid:
        channel = None
        with contextlib.suppress(poppaping.PoppaPingError):
            channel = poppaping.ensure_email_channel(user.poppaping_api_key, user.email)
        mid = poppaping.create_monitor(
            user.poppaping_api_key,
            name,
            alert_channel_ids=[channel] if channel else None,
            **_monitor_spec(i),
        )
    i.poppaping_monitor_id = mid
    db.commit()
    if i.status != states.RUNNING:  # enabled while powered off — start silenced
        with contextlib.suppress(poppaping.PoppaPingError):
            poppaping.pause_monitor(user.poppaping_api_key, mid)


def enable_monitoring(db: Session, user: User, server_id: int) -> dict:
    """One-click uptime monitoring: provision a PoppaPing account for the user's email if
    they haven't connected one, then create (or adopt) the monitor with email alerts."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if i.poppaping_monitor_id:
        return {"server_id": i.id, "monitoring": True}
    if not user.poppaping_api_key:
        secret = get_settings().WARPYARD_POPPAPING_PARTNER_SECRET
        if not secret:
            raise ServiceError(422, "Monitoring isn't available right now.")
        try:
            key = poppaping.provision_account(secret, user.email)
        except poppaping.PoppaPingError as e:
            raise ServiceError(502, e.message) from e
        if key is None:
            raise ServiceError(
                409,
                "You already have a PoppaPing account — create an API key there and connect it on your Account page.",
            )
        user.poppaping_api_key = key
        db.commit()
    try:
        _attach_monitor(db, user, i)
    except poppaping.PoppaPingError as e:
        raise ServiceError(502, e.message) from e
    return {"server_id": i.id, "monitoring": True}


def disable_monitoring(db: Session, user: User, server_id: int) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    if i.poppaping_monitor_id and user.poppaping_api_key:
        with contextlib.suppress(poppaping.PoppaPingError):
            poppaping.delete_monitor(user.poppaping_api_key, i.poppaping_monitor_id)
    i.poppaping_monitor_id = None
    db.commit()
    return {"server_id": i.id, "monitoring": False}


MONITOR_PERIODS = ("24h", "7d", "30d", "90d")


def monitoring_data(db: Session, user: User, server_id: int, period: str = "24h") -> dict:
    """Uptime %, up/down check counts and response-time history from PoppaPing."""
    i = _owned_live(db, user, server_id)
    if not i.poppaping_monitor_id or not user.poppaping_api_key:
        raise ServiceError(404, "Monitoring isn't enabled on this server.")
    if period not in MONITOR_PERIODS:
        raise ServiceError(422, f"period must be one of: {', '.join(MONITOR_PERIODS)}.")
    try:
        return poppaping.monitor_history(user.poppaping_api_key, i.poppaping_monitor_id, period)
    except poppaping.PoppaPingError as e:
        raise ServiceError(502, "Monitoring data is unavailable right now — try again shortly.") from e


# ── metrics (CPU/memory/network history from the hypervisor) ───────────────────
def guest_setup_command(i: Instance, local: bool = False) -> str | None:
    """The one-liner that installs the stats add-on on a server (run from the owner's own
    machine; `local` = the form to paste into a shell on the server itself)."""
    s = get_settings()
    inner = f"curl -fsSL {s.PUBLIC_URL.rstrip('/')}/setup.sh | WY_STATS_TOKEN={guest.token_for(i)} bash -s stats"
    if local:
        return inner
    ssh_map = next((m for m in i.edge_mappings if m.target_port == 22 and m.protocol == "tcp"), None)
    if ssh_map is None:
        return None
    return f'ssh -p {ssh_map.public_port} {s.SSH_LOGIN_USER}@{s.EDGE_HOST} "{inner}"'


def guest_stats(db: Session, user: User, server_id: int, timeframe: str = "hour") -> dict:
    """What the server reports about itself (stats add-on): memory really in use, how full
    each disk is, and their history. `agent.installed` is false until the add-on is set up;
    `setup_command` installs it."""
    i = _owned_live(db, user, server_id)
    try:
        out = guest.series(db, i, timeframe)
    except ValueError as e:
        raise ServiceError(422, str(e)) from e
    out["setup_command"] = guest_setup_command(i) or guest_setup_command(i, local=True)
    return out


def server_metrics(db: Session, user: User, server_id: int, timeframe: str = "hour") -> dict:
    from app.proxmox import ProxmoxError

    i = _owned_live(db, user, server_id)
    if not i.vmid:
        raise ServiceError(409, "The server isn't provisioned yet.")
    try:
        return vmstats.series(i.vmid, timeframe, virt=i.virt)
    except ValueError as e:
        raise ServiceError(422, str(e)) from e
    except ProxmoxError as e:
        raise ServiceError(502, "Metrics are unavailable right now — try again shortly.") from e


# ── account settings ────────────────────────────────────────────────────────────
def set_private_network(db: Session, user: User, enabled: bool) -> dict:
    """Let the user's OWN servers reach each other on the private VLAN (cross-account
    stays blocked either way). Re-pushes every server's peer allow-list."""
    from app.jobs.handlers import sync_owner_firewalls  # lazy: handlers imports service

    require_writable(db)
    user.private_network = bool(enabled)
    db.commit()
    sync_owner_firewalls(db, user)
    return {"private_network": user.private_network}


# ── account SSH keys ───────────────────────────────────────────────────────────
# Keys are account-level and injected at server creation (and re-injected on rebuild), so the
# AI flow is: add_ssh_key -> create_server -> ssh in. Adding a key does NOT touch already-running
# servers until they're rebuilt.
def _key_json(k: SshKey) -> dict:
    parts = k.public_key.split()
    fp = parts[1][:24] + "…" if len(parts) >= 2 else k.public_key[:24] + "…"
    return {"id": k.id, "name": k.name, "type": parts[0] if parts else "", "preview": fp}


def valid_ssh_key(pk: str) -> bool:
    """Well-formed OpenSSH public key: the base64 blob must parse as SSH length-prefixed
    fields, consume exactly, and its first field (algorithm) must equal the type prefix.
    A structural-only check let a malformed key through to Proxmox, which 500s and wedged
    provisioning — so validate for real here."""
    parts = pk.split()
    if len(parts) < 2:
        return False
    ktype, blob = parts[0], parts[1]
    try:
        raw = base64.b64decode(blob, validate=True)
    except (ValueError, base64.binascii.Error):
        return False
    off = 0
    fields = []
    while off < len(raw):
        if off + 4 > len(raw):
            return False
        n = struct.unpack(">I", raw[off : off + 4])[0]
        off += 4
        if off + n > len(raw):
            return False
        fields.append(raw[off : off + n])
        off += n
    return off == len(raw) and bool(fields) and fields[0].decode("ascii", "replace") == ktype


def list_ssh_keys(db: Session, user: User) -> list[dict]:
    return [_key_json(k) for k in sorted(user.ssh_keys, key=lambda k: k.id)]


def add_ssh_key(db: Session, user: User, name: str, public_key: str) -> dict:
    require_writable(db)
    pk = (public_key or "").strip()
    if not valid_ssh_key(pk):
        raise ServiceError(422, "That doesn't look like a valid SSH public key (e.g. 'ssh-ed25519 AAAA… you@host').")
    if any(k.public_key.split()[:2] == pk.split()[:2] for k in user.ssh_keys):
        raise ServiceError(409, "That key is already on your account.")
    k = SshKey(user_id=user.id, name=(name or "").strip()[:64] or "key", public_key=pk)
    db.add(k)
    note_account_event(db, user, "ssh_key.add", name=k.name)
    db.commit()
    return _key_json(k)


def remove_ssh_key(db: Session, user: User, key_id: int) -> dict:
    require_writable(db)
    k = db.get(SshKey, key_id)
    if not k or k.user_id != user.id:
        raise ServiceError(404, "No such SSH key.")
    note_account_event(db, user, "ssh_key.remove", name=k.name)
    db.delete(k)
    db.commit()
    return {"status": "removed", "id": key_id}


# ── custom domains ─────────────────────────────────────────────────────────────
def list_domains(db: Session, user: User, server_id: int) -> list[dict]:
    i = _owned_live(db, user, server_id)
    return [domain_json(r) for r in i.http_routes if r.kind == "custom"]


def add_domain(db: Session, user: User, server_id: int, hostname: str) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    host = (hostname or "").strip().lower().rstrip(".")
    if "*" in host or not FQDN_RE.match(host) or len(host) > 253:
        raise ServiceError(422, "Enter a valid domain like app.example.com (no wildcards).")
    base = get_settings().BASE_DOMAIN
    if host == base or host.endswith("." + base):
        raise ServiceError(422, f"{base} names are reserved — you already get <name>.{base} for free.")
    customs = [r for r in i.http_routes if r.kind == "custom"]
    if len(customs) >= get_settings().MAX_CUSTOM_DOMAINS:
        raise ServiceError(422, f"At most {get_settings().MAX_CUSTOM_DOMAINS} custom domains per server.")
    # global case-insensitive uniqueness (hostname is stored lowercased)
    if db.scalar(select(HttpRoute.id).where(func.lower(HttpRoute.hostname) == host)):
        raise ServiceError(409, "That domain is already in use.")
    active = dns_check.resolves_to_edge(host)
    r = HttpRoute(
        instance_id=i.id,
        hostname=host,
        target_port=80,
        kind="custom",
        status="active" if active else "pending",
    )
    db.add(r)
    db.commit()
    return domain_json(r)


def site_hosts(db: Session, label: str) -> list[str]:
    """Active custom domains of the live server called `label` — what that server's own Caddy
    must answer for besides <label>.<base domain>. A server that terminates its own TLS polls
    this (deploy/addons/setup.sh, the `domains` add-on) and adds each name to its site, so its
    certificate covers them; before that the edge passed the custom host's TLS straight to a
    VM that had no site for it and the handshake failed (found 2026-09-16). Public on purpose:
    the control plane keeps no access into tenants, and the answer is only names whose public
    DNS already points at the edge."""
    i = db.scalar(
        select(Instance).where(
            func.lower(Instance.label) == (label or "").lower(), Instance.status.notin_(states.TERMINAL_STATES)
        )
    )
    if i is None:
        return []
    return sorted(r.hostname for r in i.http_routes if r.kind == "custom" and r.status == "active")


def domains_need_update(i: Instance) -> bool:
    """True for a self-terminating server old enough to carry the tenant-TLS script that only
    knows the server's own name: its custom domains work after the one-time `domains` add-on."""
    if not i.tls_passthrough or not i.created_at:
        return False
    return i.created_at.date().isoformat() < get_settings().DOMAIN_SYNC_SINCE


def remove_domain(db: Session, user: User, server_id: int, hostname: str) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    host = (hostname or "").strip().lower().rstrip(".")
    r = next((r for r in i.http_routes if r.kind == "custom" and r.hostname == host), None)
    if not r:
        raise ServiceError(404, "No such custom domain on this server.")
    db.delete(r)
    db.commit()
    return {"status": "removed", "hostname": host}


# ── Minecraft SRV records: <name>.<base domain> with no port ───────────────────────────
MINECRAFT_PORT = 25565  # Java edition only: Bedrock and Steam games don't look up SRV


def _srv_map(i: Instance) -> EdgeMapping | None:
    """The forward a Minecraft (Java) server's SRV record should point at, else None."""
    if i.status in states.TERMINAL_STATES or not i.hostname or i.image.lgsm_game != "mcserver":
        return None
    return next(
        (
            m
            for m in i.edge_mappings
            if m.source == "system" and m.protocol == "tcp" and m.target_port == MINECRAFT_PORT
        ),
        None,
    )


def srv_work_pending(db: Session) -> bool:
    """DB-only check: is any SRV record missing or left over? (No Cloudflare call.)"""
    rows = db.scalars(
        select(Instance).where((Instance.srv_record_id.isnot(None)) | (Instance.status.notin_(states.TERMINAL_STATES)))
    ).all()
    return any(bool(_srv_map(i)) != bool(i.srv_record_id) for i in rows)


def sync_srv_records(db: Session) -> dict:
    """Make the zone's `_minecraft._tcp.<name>` SRV records match the live Minecraft (Java)
    servers: create missing, replace wrong, delete left-over. Only records carrying our
    comment are considered (app/cfdns.py). Returns the tally; raises cfdns.DnsError."""
    desired: dict[str, tuple[Instance, int]] = {}
    for i in db.scalars(select(Instance).where(Instance.status.notin_(states.TERMINAL_STATES))).all():
        m = _srv_map(i)
        if m:
            desired[f"{cfdns.PREFIX}{i.hostname}"] = (i, m.public_port)
    actual = cfdns.list_srv()
    tally = {"created": 0, "deleted": 0, "kept": 0}
    for name, rec in actual.items():
        want = desired.get(name)
        if want and rec["port"] == want[1] and rec["target"] == want[0].hostname:
            want[0].srv_record_id = rec["id"]
            tally["kept"] += 1
            continue
        cfdns.delete_srv(rec["id"])
        tally["deleted"] += 1
    for name, (i, port) in desired.items():
        rec = actual.get(name)
        if rec and rec["port"] == port and rec["target"] == i.hostname:
            continue
        i.srv_record_id = cfdns.create_srv(name, i.hostname, port)
        tally["created"] += 1
    # a server that no longer has (or wants) a record forgets its id
    for i in db.scalars(select(Instance).where(Instance.srv_record_id.isnot(None))).all():
        if not _srv_map(i):
            i.srv_record_id = None
    db.commit()
    return tally


# ── SSH gateway: jump host + tunnels (edge/warpyard-gateway.py) ────────────────────────
def ssh_jump(i: Instance) -> str | None:
    """The port-free way in: jump through the gateway, which only lets a member reach their
    own servers. The SSH session itself stays end to end with the server."""
    s = get_settings()
    if not s.GATEWAY_ENABLED or not _ssh_port(i):
        return None
    return f"ssh -J {s.gateway_host}:{s.GATEWAY_PORT} {s.SSH_LOGIN_USER}@{i.label}"


def _key_blob(public_key: str) -> str:
    parts = (public_key or "").split()
    return parts[1] if len(parts) >= 2 else ""


def gateway_grant(db: Session, public_key: str) -> dict:
    """What the holder of an SSH key may do at the gateway: reach the running servers of the
    member(s) who registered that key, and attach their tunnels. A key nobody registered, or
    one that only suspended members hold, gets nothing."""
    blob = _key_blob(public_key)
    if not blob:
        return {"member": False}
    owners = {
        k.user_id
        for k in db.scalars(select(SshKey).where(SshKey.public_key.contains(blob))).all()
        if _key_blob(k.public_key) == blob
    }
    users = [u for u in db.scalars(select(User).where(User.id.in_(owners))).all() if u.status == "active"]
    if not users:
        return {"member": False}
    ids = [u.id for u in users]
    servers = {}
    for i in db.scalars(select(Instance).where(Instance.user_id.in_(ids), Instance.status == states.RUNNING)).all():
        ssh_map = next((m for m in i.edge_mappings if m.protocol == "tcp" and m.target_port == 22), None)
        if i.ip is None or ssh_map is None:
            continue
        servers[i.label] = {"upstream": f"{i.ip.address}:22", "allow": allow_list(ssh_map)}
    tunnels = {t.name: t.port for t in db.scalars(select(Tunnel).where(Tunnel.user_id.in_(ids))).all()}
    return {"member": True, "servers": servers, "tunnels": tunnels}


def tunnel_json(t: Tunnel) -> dict:
    s = get_settings()
    hostname = f"{t.name}.{s.BASE_DOMAIN}"
    return {
        "id": t.id,
        "name": t.name,
        "hostname": hostname,
        "url": f"https://{hostname}",
        # run on the member's own machine; 3000 is whatever local port their app listens on
        "command": f"ssh -p {s.GATEWAY_PORT} -R 80:localhost:3000 {t.name}@{s.tunnel_host}",
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def list_tunnels(db: Session, user: User) -> list[dict]:
    rows = db.scalars(select(Tunnel).where(Tunnel.user_id == user.id).order_by(Tunnel.id)).all()
    return [tunnel_json(t) for t in rows]


def create_tunnel(db: Session, user: User, name: str) -> dict:
    require_writable(db)
    s = get_settings()
    if not s.GATEWAY_ENABLED:
        raise ServiceError(503, "Tunnels aren't available on this platform.")
    name = (name or "").strip().lower()
    if not re.match(LABEL_RE, name) or "--" in name:
        raise ServiceError(422, "Name must be lowercase letters, digits and single hyphens (max 63).")
    if name in s.reserved_labels():
        raise ServiceError(422, "That name is reserved.")
    if name_taken(db, name):
        raise ServiceError(422, f"The name '{name}' is taken — {name}.{s.BASE_DOMAIN} is already in use.")
    if not user.ssh_keys:
        raise ServiceError(422, "Add an SSH key to your account first — the tunnel signs you in with it.")
    mine = db.scalar(select(func.count()).select_from(Tunnel).where(Tunnel.user_id == user.id)) or 0
    if mine >= s.MAX_TUNNELS and not user.is_admin:
        raise ServiceError(422, f"At most {s.MAX_TUNNELS} tunnels per account. Delete one to make room.")
    used = set(db.scalars(select(Tunnel.port)).all())
    port = next((p for p in range(s.TUNNEL_PORT_BASE, s.TUNNEL_PORT_BASE + s.TUNNEL_PORT_COUNT) if p not in used), None)
    if port is None:
        raise ServiceError(503, "No tunnel slots are free right now.")
    t = Tunnel(user_id=user.id, name=name, port=port)
    db.add(t)
    db.add(Event(user_id=user.id, action="tunnel.create", status="succeeded", detail={"name": name}))
    db.commit()
    return tunnel_json(t)


def delete_tunnel(db: Session, user: User, tunnel_id: int) -> dict:
    require_writable(db)
    t = db.get(Tunnel, tunnel_id)
    if t is None or t.user_id != user.id:
        raise ServiceError(404, "No such tunnel.")
    name = t.name
    db.delete(t)
    db.add(Event(user_id=user.id, action="tunnel.delete", status="succeeded", detail={"name": name}))
    db.commit()
    return {"status": "deleted", "name": name}


# ── static sites (served by the edge, no server) ───────────────────────────────────────
def site_json(x: StaticSite) -> dict:
    hostname = f"{x.name}.{get_settings().BASE_DOMAIN}"
    return {
        "id": x.id,
        "name": x.name,
        "hostname": hostname,
        "url": f"https://{hostname}",
        "size_bytes": x.size_bytes,
        "files": x.file_count,
        "version": x.sha256[:12],
        "updated_at": x.updated_at.isoformat() if x.updated_at else None,
    }


def list_sites(db: Session, user: User) -> list[dict]:
    rows = db.scalars(select(StaticSite).where(StaticSite.user_id == user.id).order_by(StaticSite.name)).all()
    return [site_json(x) for x in rows]


def publish_site(
    db: Session, user: User, name: str, *, zip_bytes: bytes | None = None, files: dict | None = None
) -> dict:
    """Create the site called `name`, or replace its content if this member already owns it.
    Content comes as a .zip of the folder, or as a {path: text} map. Live within ~30 seconds
    (the edge's next poll); the first visit also waits a few seconds for its certificate."""
    require_writable(db)
    s = get_settings()
    if not s.SITES_ENABLED:
        raise ServiceError(503, "Static sites aren't available on this platform.")
    name = (name or "").strip().lower()
    if not re.match(LABEL_RE, name) or "--" in name:
        raise ServiceError(422, "Name must be lowercase letters, digits and single hyphens (max 63).")
    site = db.scalar(select(StaticSite).where(StaticSite.name == name))
    if site is not None and site.user_id != user.id:
        raise ServiceError(422, f"The name '{name}' is taken — {name}.{s.BASE_DOMAIN} is already in use.")
    if site is None:
        if name in s.reserved_labels():
            raise ServiceError(422, "That name is reserved.")
        if name_taken(db, name):
            raise ServiceError(422, f"The name '{name}' is taken — {name}.{s.BASE_DOMAIN} is already in use.")
        mine = db.scalar(select(func.count()).select_from(StaticSite).where(StaticSite.user_id == user.id)) or 0
        if mine >= s.MAX_SITES and not user.is_admin:
            raise ServiceError(422, f"At most {s.MAX_SITES} sites per account. Delete one to make room.")
    _throttle_mutation(db, user)
    try:
        packed, sha, total, count = (
            sites.normalize_zip(zip_bytes) if zip_bytes is not None else sites.normalize_files(files or {})
        )
    except sites.SiteError as e:
        raise ServiceError(422, str(e)) from e
    created = site is None
    if site is None:
        site = StaticSite(user_id=user.id, name=name, sha256=sha)
        db.add(site)
    elif site.blob is not None and site.sha256 != sha and settings_store.feature("site_history", db):
        _keep_site_version(db, site)  # the bundle being replaced stays available for rollback
    site.sha256, site.size_bytes, site.file_count, site.updated_at = sha, total, count, utcnow()
    if site.blob is None:
        site.blob = StaticSiteBlob(data=packed)
    else:
        site.blob.data = packed
    db.add(
        Event(
            user_id=user.id,
            action="site.create" if created else "site.update",
            status="succeeded",
            detail={"name": name, "files": count, "bytes": total},
        )
    )
    db.commit()
    return site_json(site)


SITE_VERSIONS_KEPT = 3  # earlier bundles per site, besides the current one


def _keep_site_version(db: Session, site: StaticSite) -> None:
    """File the site's current bundle as an earlier version and drop all but the newest
    SITE_VERSIONS_KEPT, so a site never holds more than that many extra bundles."""
    db.add(
        StaticSiteVersion(
            site_id=site.id,
            sha256=site.sha256,
            size_bytes=site.size_bytes,
            file_count=site.file_count,
            published_at=site.updated_at or utcnow(),
            data=site.blob.data,
        )
    )
    db.flush()
    ids = db.scalars(
        select(StaticSiteVersion.id).where(StaticSiteVersion.site_id == site.id).order_by(StaticSiteVersion.id.desc())
    ).all()
    if len(ids) > SITE_VERSIONS_KEPT:
        db.execute(delete(StaticSiteVersion).where(StaticSiteVersion.id.in_(ids[SITE_VERSIONS_KEPT:])))
        db.expire(site, ["versions"])


def _owned_site(db: Session, user: User, name: str) -> StaticSite:
    site = db.scalar(select(StaticSite).where(StaticSite.name == (name or "").strip().lower()))
    if site is None or site.user_id != user.id:
        raise ServiceError(404, "No such site.")
    return site


def _site_history_on(db: Session) -> None:
    if not settings_store.feature("site_history", db):
        raise ServiceError(404, "Site history isn't available on this platform.")


def _version_rows(db: Session, site_ids: list[int]) -> list:
    if not site_ids:
        return []
    v = StaticSiteVersion
    return db.execute(
        select(v.id, v.site_id, v.sha256, v.size_bytes, v.file_count, v.published_at)
        .where(v.site_id.in_(site_ids))
        .order_by(v.id.desc())
    ).all()


def _version_json(row) -> dict:
    return {
        "id": row.id,
        "sha256": row.sha256,
        "files": row.file_count,
        "size_bytes": row.size_bytes,
        "published_at": row.published_at.isoformat() if row.published_at else None,
    }


def list_site_versions(db: Session, user: User, name: str) -> list[dict]:
    """A site's earlier versions, newest first (the current one is not in the list)."""
    _site_history_on(db)
    site = _owned_site(db, user, name)
    return [_version_json(r) for r in _version_rows(db, [site.id])]


def site_history(db: Session, user: User) -> dict[str, list[dict]]:
    """Earlier versions for every site the member owns, keyed by site name (the Sites page).
    Empty when the feature is off."""
    if not settings_store.feature("site_history", db):
        return {}
    names = dict(db.execute(select(StaticSite.id, StaticSite.name).where(StaticSite.user_id == user.id)).all())
    out: dict[str, list[dict]] = {}
    for r in _version_rows(db, list(names)):
        out.setdefault(names[r.site_id], []).append(_version_json(r))
    return out


def rollback_site(db: Session, user: User, name: str, version_id: int | str) -> dict:
    """Make an earlier version of a site current again. The version that was current takes its
    place in the history, so a rollback can itself be undone. Live on the edge's next poll."""
    require_writable(db)
    _site_history_on(db)
    site = _owned_site(db, user, name)
    try:
        version = db.get(StaticSiteVersion, int(version_id))
    except (TypeError, ValueError):
        version = None
    if version is None or version.site_id != site.id or site.blob is None:
        raise ServiceError(404, "No such version.")
    _throttle_mutation(db, user)
    old = (site.sha256, site.size_bytes, site.file_count, site.updated_at or utcnow(), site.blob.data)
    restored = version.sha256
    site.sha256, site.size_bytes, site.file_count, site.updated_at = (
        version.sha256,
        version.size_bytes,
        version.file_count,
        utcnow(),
    )
    site.blob.data = version.data
    # the same row now holds what was current: the count of kept versions does not change
    version.sha256, version.size_bytes, version.file_count, version.published_at, version.data = old
    db.add(
        Event(
            user_id=user.id,
            action="site.rollback",
            status="succeeded",
            detail={"name": site.name, "sha256": restored[:12]},
        )
    )
    db.commit()
    return site_json(site)


def delete_site(db: Session, user: User, name: str) -> dict:
    require_writable(db)
    site = db.scalar(select(StaticSite).where(StaticSite.name == (name or "").strip().lower()))
    if site is None or site.user_id != user.id:
        raise ServiceError(404, "No such site.")
    gone = site.name
    db.delete(site)
    db.add(Event(user_id=user.id, action="site.delete", status="succeeded", detail={"name": gone}))
    db.commit()
    return {"status": "deleted", "name": gone}


# ── ports (self-serve raw TCP/UDP forwards through the edge) ─────────────────────────
# System forwards (SSH + image-declared game ports) are created at provision and stay
# platform-managed; users can publish extra ports (mod voice chat, RCON, a second service)
# without an admin touching the DB. The edge agent picks new mappings up on its next poll.

# never forward to these: 22 already has the system SSH forward, 25 is blocked at the
# VLAN firewall anyway (forwarding it would just look broken)
_BLOCKED_TARGET_PORTS = {22: "SSH already has a forward (see Access).", 25: "Outbound mail is blocked platform-wide."}


def allow_list(m: EdgeMapping) -> list[str]:
    return [c for c in (m.allow_from or "").split(",") if c]


def port_json(m: EdgeMapping, host: str) -> dict:
    return {
        "id": m.id,
        "protocol": m.protocol,
        "port": m.target_port,
        "endpoint": f"{host}:{m.public_port}",
        "public_port": m.public_port,
        "source": m.source,
        "allow_from": allow_list(m),  # [] = anyone
    }


def parse_cidrs(value) -> list[str]:
    """A clean allow-list from user input (a list, or text split on commas/spaces): IPv4
    addresses or ranges, normalised (203.0.113.7 -> 203.0.113.7/32), de-duplicated."""
    items = value if isinstance(value, list | tuple) else re.split(r"[\s,]+", str(value or ""))
    out: list[str] = []
    for raw in items:
        raw = str(raw).strip()
        if not raw:
            continue
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise ServiceError(
                422, f"'{raw[:40]}' isn't an IPv4 address or range like 203.0.113.7 or 203.0.113.0/24."
            ) from None
        if net.version != 4:
            raise ServiceError(422, "IPv4 addresses only — the edge's forwards are IPv4.")
        if net.prefixlen < 8:
            raise ServiceError(422, f"'{raw[:40]}' is too wide; leave the list empty to allow anyone.")
        if str(net) not in out:
            out.append(str(net))
    if len(out) > get_settings().MAX_ALLOW_CIDRS:
        raise ServiceError(422, f"At most {get_settings().MAX_ALLOW_CIDRS} addresses or ranges per port.")
    return sorted(out)


def set_port_access(db: Session, user: User, server_id: int, mapping_id: int | str, allow_from) -> dict:
    """Limit who can connect to one of a server's public ports (SSH, a game port, a port the
    owner opened) to a list of source addresses; an empty list opens it to anyone again.
    Enforced on the edge within about 30 seconds — and by the SSH gateway for jumps."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    try:
        mid = int(mapping_id)
    except (TypeError, ValueError):
        mid = 0
    m = next((m for m in i.edge_mappings if m.id == mid), None)
    if not m:
        raise ServiceError(404, "No such port on this server.")
    cidrs = parse_cidrs(allow_from)
    m.allow_from = ",".join(cidrs) or None
    db.add(
        Event(
            user_id=user.id,
            instance_id=i.id,
            action="port.access",
            status="succeeded",
            detail={"protocol": m.protocol, "port": m.target_port, "allow_from": cidrs},
        )
    )
    db.commit()
    return port_json(m, _ports_host(i))


def _ports_host(i: Instance) -> str:
    return i.hostname or get_settings().EDGE_HOST


def list_ports(db: Session, user: User, server_id: int) -> list[dict]:
    i = _owned_live(db, user, server_id)
    host = _ports_host(i)
    return [port_json(m, host) for m in sorted(i.edge_mappings, key=lambda m: m.public_port)]


def _alloc_public_port(db: Session) -> int:
    """Next free edge port in the self-serve band. Global across protocols — one public
    port maps to one VM port, full stop (cheap at this fleet size, simple to reason about)."""
    s = get_settings()
    lo, hi = s.USER_FORWARD_BASE, s.USER_FORWARD_BASE + 9999
    used = set(db.scalars(select(EdgeMapping.public_port).where(EdgeMapping.public_port.between(lo, hi))))
    for p in range(lo, hi + 1):
        if p not in used:
            return p
    raise ServiceError(503, "No free edge ports — contact the admin.")


def _claim_public_port(db: Session, instance: Instance, proto: str, wanted: int | str) -> int:
    """An exact public port the caller asked for (docs/NETWORK.md "Choosing the public port").
    Game servers whose clients are told the server's own port, or use TCP and UDP on one number
    (Satisfactory, 7 Days to Die, Project Zomboid), need public == VM port. The number must be
    in the self-serve band and free for this protocol; the other protocol may already hold it
    only on this same server, so two tenants never share a number."""
    s = get_settings()
    lo, hi = s.USER_FORWARD_BASE, s.USER_FORWARD_BASE + 9999
    try:
        p = int(wanted)
    except (TypeError, ValueError):
        raise ServiceError(422, "public_port must be a number.") from None
    if not lo <= p <= hi:
        raise ServiceError(422, f"public_port must be between {lo} and {hi}.")
    taken = db.scalars(select(EdgeMapping).where(EdgeMapping.public_port == p)).all()
    if any(m.protocol == proto for m in taken):
        raise ServiceError(409, f"Public port {proto}:{p} is taken.")
    if any(m.instance_id != instance.id for m in taken):
        raise ServiceError(409, f"Public port {p} is used by another server.")
    return p


def open_port(
    db: Session,
    user: User,
    server_id: int,
    protocol: str,
    port: int | str,
    public_port: int | str | None = None,
) -> dict:
    """Publish a port the server listens on: allocates a public edge port and forwards it
    (TCP or UDP). Live within ~30s of the edge agent's next sync. With `public_port` the caller
    picks the exact public number (see _claim_public_port)."""
    require_writable(db)
    i = _owned_live(db, user, server_id)
    proto = (protocol or "").strip().lower()
    if proto not in ("tcp", "udp"):
        raise ServiceError(422, "Protocol must be tcp or udp.")
    try:
        target = int(port)
    except (TypeError, ValueError):
        target = 0
    if not 1 <= target <= 65535:
        raise ServiceError(422, "Port must be 1-65535.")
    if target in _BLOCKED_TARGET_PORTS:
        raise ServiceError(422, _BLOCKED_TARGET_PORTS[target])
    if any(m.protocol == proto and m.target_port == target for m in i.edge_mappings):
        raise ServiceError(409, f"{proto}:{target} is already forwarded on this server.")
    cap = get_settings().MAX_USER_PORTS
    if sum(1 for m in i.edge_mappings if m.source == "user") >= cap:
        raise ServiceError(422, f"At most {cap} extra ports per server.")
    public = _claim_public_port(db, i, proto, public_port) if public_port not in (None, "") else _alloc_public_port(db)
    m = EdgeMapping(
        instance_id=i.id,
        protocol=proto,
        public_port=public,
        target_port=target,
        source="user",
    )
    db.add(m)
    db.commit()
    return port_json(m, _ports_host(i))


def close_port(db: Session, user: User, server_id: int, mapping_id: int | str) -> dict:
    require_writable(db)
    i = _owned_live(db, user, server_id)
    try:
        mid = int(mapping_id)
    except (TypeError, ValueError):
        mid = 0
    m = next((m for m in i.edge_mappings if m.id == mid and m.source == "user"), None)
    if not m:
        raise ServiceError(404, "No such port on this server (system forwards can't be removed).")
    db.delete(m)
    db.commit()
    return {"status": "closed", "protocol": m.protocol, "port": m.target_port}


# ── AI key (one virtual key per member for the shared LLM endpoint) ──────────────────
# The GPU host is a shared best-effort resource: capacity control is entirely per-key
# (rpm + parallel caps set at mint). The key never touches a guest — it works the same
# from any server, container, or the member's laptop.


def ai_key_json(k: AiKey | None, with_usage: bool = False) -> dict:
    s = get_settings()
    if not k:
        return {"enabled": False, "available": aihub.enabled()}
    out = {
        "enabled": True,
        "available": aihub.enabled(),
        "key": k.litellm_key,
        "endpoint": s.AIHUB_PUBLIC_URL,
        "models": s.aihub_models(),
        "rpm_limit": s.AIHUB_RPM_LIMIT,
        "created_at": k.created_at.isoformat() if k.created_at else None,
    }
    if with_usage:
        # best-effort: the GPU host reboots (it's a repurposed mining VM) — the card
        # must render without it, so usage failures degrade to None, never an error
        try:
            out["usage"] = aihub.key_info(k.litellm_key)
        except aihub.AiHubError:
            out["usage"] = None
    return out


def get_ai_key(db: Session, user: User, with_usage: bool = False) -> dict:
    return ai_key_json(db.scalar(select(AiKey).where(AiKey.user_id == user.id)), with_usage)


def enable_ai_key(db: Session, user: User) -> dict:
    require_writable(db)
    if not aihub.enabled():
        raise ServiceError(503, "The AI endpoint isn't configured on this platform.")
    existing = db.scalar(select(AiKey).where(AiKey.user_id == user.id))
    if existing:
        return ai_key_json(existing)
    alias = f"wy-user-{user.id}-v1"
    try:
        key = aihub.mint_key(alias)
    except aihub.AiHubError as e:
        raise ServiceError(503, e.message) from e
    k = AiKey(user_id=user.id, litellm_key=key, key_alias=alias, alias_version=1)
    db.add(k)
    db.add(Event(user_id=user.id, action="ai_key.enable", status="ok", detail={"alias": alias}))
    db.commit()
    return ai_key_json(k)


def rotate_ai_key(db: Session, user: User) -> dict:
    """Mint-then-revoke under a fresh alias — the member is never left keyless when the
    mint fails, and unique-alias collisions can't happen."""
    require_writable(db)
    if not aihub.enabled():
        raise ServiceError(503, "The AI endpoint isn't configured on this platform.")
    k = db.scalar(select(AiKey).where(AiKey.user_id == user.id))
    if not k:
        raise ServiceError(404, "No AI key on this account — enable it first.")
    alias = f"wy-user-{user.id}-v{k.alias_version + 1}"
    try:
        new_key = aihub.mint_key(alias)
    except aihub.AiHubError as e:
        raise ServiceError(503, e.message) from e
    old_key = k.litellm_key
    k.litellm_key = new_key
    k.key_alias = alias
    k.alias_version += 1
    db.add(Event(user_id=user.id, action="ai_key.rotate", status="ok", detail={"alias": alias}))
    db.commit()
    # best-effort — a leftover key is caught by the aihub-audit admin sweep
    with contextlib.suppress(aihub.AiHubError):
        aihub.revoke_key(old_key)
    return ai_key_json(k)


def disable_ai_key(db: Session, user: User) -> dict:
    require_writable(db)
    k = db.scalar(select(AiKey).where(AiKey.user_id == user.id))
    if not k:
        return {"enabled": False, "available": aihub.enabled()}
    try:
        aihub.revoke_key(k.litellm_key)
    except aihub.AiHubError as e:
        # the hub being down must not strand the row — surface it and keep state as-is
        raise ServiceError(503, e.message) from e
    db.delete(k)
    db.add(Event(user_id=user.id, action="ai_key.disable", status="ok", detail={"alias": k.key_alias}))
    db.commit()
    return {"enabled": False, "available": aihub.enabled()}


# ── admin: people & platform (People page, /api/v1/admin) ──────────────────────────
# Every admin function takes the ACTING admin first and records an Event under their user_id
# with the target in `detail`, so the audit log answers "who did what to whom". Admin
# operations are exempt from the read-only guard (they're how it gets switched off).
ADMIN_QUOTA_FIELDS = ("max_instances", "max_vcpus", "max_disk_gb", "max_invites")


def _require_admin(user: User) -> None:
    if not user.is_admin:
        raise ServiceError(403, "Admins only.")


def _admin_target(db: Session, user_id: int) -> User:
    target = db.get(User, user_id)
    if target is None:
        raise ServiceError(404, "No such user.")
    return target


def _invites_used(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(Invite).where(Invite.created_by == user.id)) or 0


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def admin_user_json(db: Session, u: User) -> dict:
    live = live_servers(db, u)
    invites_used = _invites_used(db, u)
    return {
        "id": u.id,
        "email": u.email,
        "is_admin": u.is_admin,
        "status": u.status,
        "servers": {
            "live": len(live),
            "running": sum(1 for i in live if i.status == states.RUNNING),
            "max": u.max_instances,
        },
        "vcpus": {"used": sum(i.plan.vcpus for i in live), "max": u.max_vcpus},
        "disk_gb": {"used": sum(i.plan.disk_gb for i in live), "max": u.max_disk_gb},
        # this month's transfer (in + out) across the live servers, GB
        "transfer_gb": round(sum(usage.transfer_json(i)["used_gb"] for i in live), 1),
        # admins are unlimited: `left` is None for them
        "invites": {
            "used": invites_used,
            "max": u.max_invites,
            "left": None if u.is_admin else max(0, u.max_invites - invites_used),
        },
        "last_login_at": _iso(u.last_login_at),
        "created_at": _iso(u.created_at),
        # sign-in security (app/lockout.py, app/twofactor.py)
        "locked_minutes": lockout.locked_minutes(u),
        "locked_until": _iso(u.locked_until) if lockout.locked_minutes(u) else None,
        "totp_enabled_at": _iso(u.totp_enabled_at) if twofactor.is_enabled(u) else None,
    }


def admin_list_users(db: Session, admin: User) -> list[dict]:
    _require_admin(admin)
    return [admin_user_json(db, u) for u in db.scalars(select(User).order_by(User.id)).all()]


def admin_get_user(db: Session, admin: User, user_id: int) -> dict:
    """One user with their live servers (label/status/plan/hostname — enough to recognise
    each one; server pages stay owner-only, so no deep link unless it's the admin's own)."""
    _require_admin(admin)
    target = _admin_target(db, user_id)
    out = admin_user_json(db, target)
    out["server_list"] = [
        {
            "id": i.id,
            "label": i.label,
            "status": i.status,
            "plan": i.plan.slug,
            "hostname": i.hostname,
            "suspended_at": _iso(i.suspended_at),
            "transfer": usage.transfer_json(i),
            "cpu_alerted_at": _iso(i.cpu_alerted_at),
        }
        for i in live_servers(db, target)
    ]
    return out


def admin_update_user(db: Session, admin: User, user_id: int, **fields) -> dict:
    """Edit quotas (ADMIN_QUOTA_FIELDS) and/or `is_admin`. An admin can't remove their own
    admin access — the platform would be one click from having no admin at all."""
    _require_admin(admin)
    target = _admin_target(db, user_id)
    changes: dict = {}
    for name in ADMIN_QUOTA_FIELDS:
        if fields.get(name) is None:
            continue
        try:
            value = int(fields[name])
        except (TypeError, ValueError) as e:
            raise ServiceError(422, f"{name} must be a whole number.") from e
        if value < 0:
            raise ServiceError(422, f"{name} can't be negative.")
        if value != getattr(target, name):
            changes[name] = {"from": getattr(target, name), "to": value}
            setattr(target, name, value)
    if fields.get("is_admin") is not None:
        want = bool(fields["is_admin"])
        if target.id == admin.id and not want:
            raise ServiceError(409, "You can't remove your own admin access.")
        if want != target.is_admin:
            changes["is_admin"] = {"from": target.is_admin, "to": want}
            target.is_admin = want
    if changes:
        db.add(
            Event(
                user_id=admin.id,
                action="admin.user.update",
                status="succeeded",
                detail={"target_user_id": target.id, "target": target.email, "changes": changes},
            )
        )
        db.commit()
    return admin_user_json(db, target)


def admin_suspend_user(db: Session, admin: User, user_id: int) -> dict:
    """Lock the account and power its servers down.

    Account: status=suspended — every auth path (web session, login, password reset, API
    key, OAuth/MCP token, gate) already rejects a non-active user, so nothing needs revoking;
    the tokens simply stop working and start working again on unsuspend.

    Servers: each live one gets suspended_at stamped now, and those in a settled power state
    (running/stopped/sleeping) get an `instance.suspend` job — graceful shutdown if running,
    then the `suspended` state, which no user verb can leave. A server mid-job (provisioning,
    resizing, …) or in error is stamped but left alone: it's listed under `skipped` in the
    audit event, and the owner can't act on it anyway while locked out."""
    _require_admin(admin)
    target = _admin_target(db, user_id)
    if target.id == admin.id:
        raise ServiceError(409, "You can't suspend yourself.")
    if target.status == "suspended":
        return admin_user_json(db, target)
    now = utcnow()
    target.status = "suspended"
    queued, skipped = [], []
    for i in live_servers(db, target):
        i.suspended_at = now
        if not states.can_enqueue("instance.suspend", i.status):
            skipped.append({"id": i.id, "status": i.status})
            continue
        try:
            queue.enqueue(db, "instance.suspend", instance_id=i.id)
        except queue.JobConflict:
            skipped.append({"id": i.id, "status": i.status})
            continue
        db.add(Event(user_id=admin.id, instance_id=i.id, action="instance.suspend", status="started", detail={}))
        queued.append(i.id)
    db.add(
        Event(
            user_id=admin.id,
            action="admin.user.suspend",
            status="succeeded",
            detail={"target_user_id": target.id, "target": target.email, "stopped": queued, "skipped": skipped},
        )
    )
    db.commit()
    return admin_user_json(db, target)


def admin_unsuspend_user(db: Session, admin: User, user_id: int) -> dict:
    """Reopen the account. Suspended servers become `stopped` (never auto-started — the owner
    boots what they want) and suspended_at clears. A suspend job still waiting in the queue
    is withdrawn so it can't land after the reopen; one already running finishes (the admin
    unsuspends again once it has — the page shows the state)."""
    _require_admin(admin)
    target = _admin_target(db, user_id)
    target.status = "active"
    reopened = []
    for i in live_servers(db, target):
        for job in db.scalars(
            select(Job).where(Job.instance_id == i.id, Job.type == "instance.suspend", Job.status == "queued")
        ).all():
            db.delete(job)
        if i.status == states.SUSPENDED:
            states.transition(i, states.STOPPED)
            db.add(
                Event(user_id=admin.id, instance_id=i.id, action="instance.unsuspend", status="succeeded", detail={})
            )
            reopened.append(i.id)
        i.suspended_at = None
    db.add(
        Event(
            user_id=admin.id,
            action="admin.user.unsuspend",
            status="succeeded",
            detail={"target_user_id": target.id, "target": target.email, "reopened": reopened},
        )
    )
    db.commit()
    return admin_user_json(db, target)


def admin_unlock_user(db: Session, admin: User, user_id: int) -> dict:
    """Clear a sign-in lockout early (the owner is waiting, the admin trusts the story).
    Idempotent — unlocking an unlocked account only clears stale failure counters."""
    _require_admin(admin)
    target = _admin_target(db, user_id)
    was_locked = lockout.locked_minutes(target)
    lockout.clear(target)
    db.add(
        Event(
            user_id=admin.id,
            action="admin.user.unlock",
            status="succeeded",
            detail={"target_user_id": target.id, "target": target.email, "was_locked": bool(was_locked)},
        )
    )
    db.commit()
    return admin_user_json(db, target)


def admin_reset_2fa(db: Session, admin: User, user_id: int) -> dict:
    """Lockout recovery: drop the account's TOTP secret and recovery codes so the password
    alone signs in again. The owner is told by email; they re-enrol from Account → Security."""
    _require_admin(admin)
    target = _admin_target(db, user_id)
    if not twofactor.is_enabled(target):
        raise ServiceError(409, "Two-factor isn't on for this account.")
    twofactor.disable(target)
    db.add(
        Event(
            user_id=admin.id,
            action="admin.user.reset_2fa",
            status="succeeded",
            detail={"target_user_id": target.id, "target": target.email},
        )
    )
    db.commit()
    mailer.send_2fa_reset_notice(target.email)
    return admin_user_json(db, target)


def platform_settings(db: Session | None = None) -> dict:
    return settings_store.all_settings(db)


def admin_set_platform(db: Session, admin: User, **values) -> dict:
    """Update the admin-editable platform switches (settings_store.DEFAULTS). Unknown keys
    are rejected; None means "leave as is"."""
    _require_admin(admin)
    unknown = set(values) - set(settings_store.DEFAULTS)
    if unknown:
        raise ServiceError(422, f"Unknown setting(s): {', '.join(sorted(unknown))}.")
    changes = {}
    for key, value in values.items():
        if value is None:
            continue
        value = bool(value) if isinstance(settings_store.DEFAULTS[key], bool) else str(value).strip()[:300]
        if settings_store.get(key, db=db) != value:
            settings_store.set(db, key, value)
            changes[key] = value
    if changes:
        db.add(Event(user_id=admin.id, action="admin.platform.update", status="succeeded", detail=changes))
        db.commit()
    return platform_settings(db)


def recheck_pending_domains(db: Session) -> int:
    """Flip pending custom domains to active once their DNS points at the edge. Called
    periodically by the worker (see app/jobs/worker.py)."""
    pending = db.scalars(
        select(HttpRoute)
        .join(Instance, HttpRoute.instance_id == Instance.id)
        .where(
            HttpRoute.kind == "custom",
            HttpRoute.status == "pending",
            Instance.status.notin_(states.TERMINAL_STATES),
        )
    ).all()
    flipped = 0
    for r in pending:
        if dns_check.resolves_to_edge(r.hostname):
            r.status = "active"
            flipped += 1
    if flipped:
        db.commit()
    return flipped
