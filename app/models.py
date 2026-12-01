from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import get_settings
from app.database import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | suspended
    # opt-in: let THIS user's own servers reach each other on the tenant VLAN. Cross-account
    # is never reachable regardless. Off by default.
    private_network: Mapped[bool] = mapped_column(Boolean, default=False)
    # every member can invite a couple of friends (admins are unlimited)
    max_invites: Mapped[int] = mapped_column(Integer, default=2)
    # PoppaPing API key (monitors:write) for one-click uptime monitoring of servers
    poppaping_api_key: Mapped[str | None] = mapped_column(String(100))
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64))
    # Per-user quotas — the platform must enforce these before Proxmox does. On a typical
    # single-host deployment CPU/RAM are abundant; disk is usually the real cap.
    max_instances: Mapped[int] = mapped_column(Integer, default=15)
    max_vcpus: Mapped[int] = mapped_column(Integer, default=32)
    max_disk_gb: Mapped[int] = mapped_column(Integer, default=300)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # last successful web login / API-key use / OAuth-token use (touched at most every 5 min)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # per-account lockout (app/lockout.py): wrong passwords / 2FA codes inside the window count
    # up; at the threshold the account is locked until `locked_until`. A good login resets.
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failed_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # optional TOTP two-factor (app/twofactor.py). `totp_secret` is only live once
    # `totp_enabled_at` is set; `recovery_codes` is a JSON list of sha256 hex digests of the
    # unused one-time codes.
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    totp_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovery_codes: Mapped[str | None] = mapped_column(Text)

    ssh_keys: Mapped[list["SshKey"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    instances: Mapped[list["Instance"]] = relationship(back_populates="user")


LOGIN_TOUCH_SECONDS = 300


def touch_last_login(user: User) -> bool:
    """Stamp User.last_login_at, but only when it's older than 5 minutes — one cheap write
    per burst of activity, never one per request. Returns True when a write is pending."""
    now = utcnow()
    last = user.last_login_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)  # sqlite round-trips naive
    if last is not None and (now - last).total_seconds() < LOGIN_TOUCH_SECONDS:
        return False
    user.last_login_at = now
    return True


class PlatformSetting(Base):
    """Admin-editable platform switches (app/settings_store.py), so a flip takes effect
    without a redeploy. `value` is JSON-encoded so booleans and strings round-trip."""

    __tablename__ = "platform_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OAuthClient(Base):
    """A dynamically-registered OAuth client (an MCP client like Claude/Cursor). Public
    clients using PKCE — no client secret."""

    __tablename__ = "oauth_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    client_name: Mapped[str | None] = mapped_column(String(128))
    redirect_uris: Mapped[str] = mapped_column(Text)  # newline-separated
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthCode(Base):
    """Short-lived authorization code (PKCE). Exchanged once for a token."""

    __tablename__ = "oauth_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(48), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    redirect_uri: Mapped[str] = mapped_column(Text)
    code_challenge: Mapped[str] = mapped_column(String(128))  # S256
    scope: Mapped[str] = mapped_column(String(128), default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)


class OAuthToken(Base):
    """Bearer access token the MCP server validates. Opaque; `token` holds its sha256 hex
    (oauth.token_hash), never the token itself."""

    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(48))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    scope: Mapped[str] = mapped_column(String(128), default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship()


class AiKey(Base):
    """A member's virtual key for the shared AI endpoint (LiteLLM on the GPU host). One
    per user. Stored plaintext by design: LiteLLM can't re-show key material, and lost-key
    churn breaks members' running apps — the DB sits on the same box as the env that holds
    every other credential, so hashing here would be theater, not defense. `alias_version`
    supports rotate-as-mint-then-revoke (LiteLLM aliases are unique, so each rotation
    mints under a fresh alias before the old key is revoked)."""

    __tablename__ = "ai_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    litellm_key: Mapped[str] = mapped_column(String(128))
    key_alias: Mapped[str] = mapped_column(String(64), unique=True)  # wy-user-<id>-v<n>
    alias_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship()


class ApiKey(Base):
    """A user's API key for the REST API (and, later, MCP). Only the hash is stored; the
    full key `wy_<secret>` is shown once at creation. `prefix` is for display/identification."""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    prefix: Mapped[str] = mapped_column(String(16), index=True)  # e.g. "wy_a1b2c3d4"
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # sha256 of full key
    # "full" = everything the account can do; "read" = GET/HEAD only (api_auth.api_user enforces it)
    scope: Mapped[str] = mapped_column(String(16), default="full", server_default="full")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User"] = relationship()


class InviteRequest(Base):
    """Public 'request an invite' form on the marketing site — admins approve or dismiss
    from the /invites page (approve mints an email-pinned invite and sends it)."""

    __tablename__ = "invite_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    message: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending | invited | dismissed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Invite(Base):
    """Invite-only signup: an admin mints a token; whoever redeems it becomes a
    member. Single-use, optionally email-pinned."""

    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255))  # optional: pin to one address
    note: Mapped[str | None] = mapped_column(String(120))  # e.g. "for Sam"
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    redeemed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SshKey(Base):
    __tablename__ = "ssh_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    public_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="ssh_keys")


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(32), unique=True)  # e.g. wy-1-1
    name: Mapped[str] = mapped_column(String(64))
    vcpus: Mapped[int] = mapped_column(Integer)
    memory_mb: Mapped[int] = mapped_column(Integer)
    disk_gb: Mapped[int] = mapped_column(Integer)
    transfer_gb: Mapped[int] = mapped_column(Integer)  # monthly; size against your upstream bandwidth
    net_mbps: Mapped[int] = mapped_column(Integer, default=100)  # Proxmox NIC rate limit
    price_cents: Mapped[int] = mapped_column(Integer)  # flat monthly, prepaid
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class Image(Base):
    __tablename__ = "images"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)  # e.g. ubuntu-24.04
    name: Mapped[str] = mapped_column(String(128))
    distro: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(32))
    template_vmid: Mapped[int] = mapped_column(Integer)  # cloud-init golden template on the node
    min_disk_gb: Mapped[int] = mapped_column(Integer, default=10)
    # qemu (full VM) | lxc (container). LXC images provision from an ostemplate tarball
    # instead of cloning template_vmid (which is 0/meaningless for them).
    virt: Mapped[str] = mapped_column(String(8), default="qemu")
    # LXC only: the vztmpl volid, e.g. local:vztmpl/wy-ubuntu-24.04-ct.tar.zst
    ostemplate: Mapped[str] = mapped_column(String(255), default="")
    # Image lifecycle: active | deprecated (existing instances keep it,
    # new creates rejected) | retired. Private images add: building (image.save job in
    # flight) | error (the save failed; `error` says why — delete and retry)
    status: Mapped[str] = mapped_column(String(20), default="active")
    # os | app | game — groups the create picker and drives what usage info we surface;
    # custom = a member's private image saved from one of their servers
    category: Mapped[str] = mapped_column(String(16), default="os")
    # Private images ("save server as image"): owner_id set = visible/creatable only by that
    # user; NULL = platform-curated. source_instance_id records which server it came from (no
    # FK: it's provenance only, and a second FK path would make Instance.image ambiguous).
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    source_instance_id: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)  # populated when status == error
    # LinuxGSM server code for game images (e.g. mcserver) — the shared LGSM base template
    # installs this game on first boot. Empty for non-game images.
    lgsm_game: Mapped[str] = mapped_column(String(32), default="")
    # ports the edge should forward (raw L4), CSV of proto:port, e.g. "tcp:25565" or "udp:2456,udp:2457"
    ports: Mapped[str] = mapped_column(String(128), default="")
    # recommended plan slug — the create page pre-selects this size when the image is chosen
    # (e.g. CS2 needs a big-disk plan). Empty = leave the cheapest default.
    default_plan: Mapped[str] = mapped_column(String(32), default="")
    # one-line tagline for the create picker (e.g. "Blog & site builder")
    blurb: Mapped[str | None] = mapped_column(String(120))
    # human usage/connect instructions shown on the server page ({endpoint} is substituted)
    guidance: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Instance(Base):
    __tablename__ = "instances"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    image_id: Mapped[int] = mapped_column(ForeignKey("images.id"))
    label: Mapped[str] = mapped_column(String(63))  # DNS-safe; becomes <label>.<BASE_DOMAIN>
    hostname: Mapped[str | None] = mapped_column(String(255), unique=True)  # FQDN, set at provision
    status: Mapped[str] = mapped_column(String(20), default="provisioning", index=True)
    vmid: Mapped[int | None] = mapped_column(Integer, unique=True)  # assigned by create job
    node: Mapped[str] = mapped_column(String(64), default=lambda: get_settings().PROXMOX_NODE)
    # stamped from the image at create time so a later image edit never flips how an
    # existing server is driven (qemu | lxc)
    virt: Mapped[str] = mapped_column(String(8), default="qemu")
    # True = the VM terminates its own HTTPS (Caddy via cloud-init) and the edge SNI-passes
    # :443 straight through, so the edge never sees plaintext. False (legacy) = edge terminates.
    tls_passthrough: Mapped[bool] = mapped_column(Boolean, default=False)
    # True = require a logged-in Warpyard member to reach this server's web ingress. The edge
    # forward-auths every request to the control plane; unauthenticated visitors get bounced to
    # the platform login. Forces edge-terminated TLS (the edge must see the request to gate it),
    # so it overrides tls_passthrough while on. Off by default.
    gated: Mapped[bool] = mapped_column(Boolean, default=False)
    # delete protection: while True, instance.destroy and instance.rebuild are refused everywhere
    # (service.PROTECTED_VERBS; queue.enqueue is the last line of defence)
    protected: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # the owner's own bookkeeping (service.set_metadata): free text, and up to 8 short tags
    notes: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    # True = the edge prefixes every passed-through TLS connection with a PROXY protocol v2
    # header so the VM sees the visitor's real address (its Caddy must accept it first:
    # `listener_wrappers { proxy_protocol { allow <edge wg ip>/32 } tls }`, or its HTTPS
    # breaks). Only meaningful with tls_passthrough. Operator-set; off by default.
    proxy_protocol: Mapped[bool] = mapped_column(Boolean, default=False)
    # True = disk is on the ZFS-encrypted pool (aes-256-gcm). Full-clone only (slower create).
    encrypted: Mapped[bool] = mapped_column(Boolean, default=False)
    # User-supplied `#cloud-config` YAML (validated, platform keys rejected) merged onto the
    # platform user-data at create AND rebuild. VMs only — LXC has no cloud-init.
    user_data: Mapped[str | None] = mapped_column(Text)
    # Branch previews (<slug>--<label> hostnames routed to this server). Owner-enabled —
    # requires push-to-deploy v2 on the server (deploy image v2 or the updated add-on);
    # the edge only renders the preview pattern for servers with this on.
    previews_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Cloudflare id of this server's _minecraft._tcp SRV record (app/cfdns.py); set = players
    # can connect to <name>.<base domain> with no port
    srv_record_id: Mapped[str | None] = mapped_column(String(64))
    # Backups add-on: nightly vzdump to PBS + on-demand. Off by default.
    backups_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Automatic safety snapshot before disruptive actions (resize/restore/scheduled restart);
    # on by default, per-server opt-out. See docs/SNAPSHOTS.md.
    auto_snapshots: Mapped[bool] = mapped_column(Boolean, default=True)
    last_backup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Scheduled nightly restart (game servers): HH:MM UTC; skipped while players are online
    restart_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    restart_at: Mapped[str | None] = mapped_column(String(5))
    last_auto_restart_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Auto-sleep (scale-to-zero): 0 = off; N = power off after N idle days (per hypervisor
    # metrics), wake on the first web visit. slept_at is set while asleep/waking, cleared
    # once the server is running again.
    autosleep_days: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    slept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # PoppaPing monitor watching this server (one-click from the server page)
    poppaping_monitor_id: Mapped[str | None] = mapped_column(String(64))
    # last "sustained high CPU" notice (app/usage.py); silence for CPU_ALERT_COOLDOWN_HOURS after it
    cpu_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # stats add-on (app/guest.py): when the server last reported about itself, what it said
    # (memory + per-filesystem usage), and whether the "disk almost full" email is out
    guest_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    guest_report: Mapped[dict | None] = mapped_column(JSON)
    guest_disk_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)  # populated when status == error
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    destroy_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # non-payment grace
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user: Mapped["User"] = relationship(back_populates="instances")
    plan: Mapped["Plan"] = relationship()
    image: Mapped["Image"] = relationship()
    ip: Mapped["IpAddress | None"] = relationship(back_populates="instance", uselist=False)
    http_routes: Mapped[list["HttpRoute"]] = relationship(back_populates="instance", cascade="all, delete-orphan")
    edge_mappings: Mapped[list["EdgeMapping"]] = relationship(back_populates="instance", cascade="all, delete-orphan")
    usage: Mapped["InstanceUsage | None"] = relationship(back_populates="instance", uselist=False)


class IpAddress(Base):
    """Tenant-VLAN IPAM pool. Seeded by ops script; the control plane is the only
    allocator. The same row that feeds cloud-init also generates the Proxmox
    ipfilter anti-spoof entries (one source of truth, never hand-edited)."""

    __tablename__ = "ip_addresses"

    id: Mapped[int] = mapped_column(primary_key=True)
    address: Mapped[str] = mapped_column(String(45), unique=True)
    prefix_len: Mapped[int] = mapped_column(Integer, default=24)
    gateway: Mapped[str] = mapped_column(String(45))
    instance_id: Mapped[int | None] = mapped_column(ForeignKey("instances.id"), unique=True, index=True)
    reserved: Mapped[bool] = mapped_column(Boolean, default=False)  # infra addresses, never allocated
    mac: Mapped[str | None] = mapped_column(String(17))  # pinned at allocation for ipfilter

    instance: Mapped["Instance | None"] = relationship(back_populates="ip")


class HttpRoute(Base):
    """Netlify-style ingress: <hostname> is served by the edge (Caddy on a small
    public VPS) which proxies over WireGuard to the instance's tenant-VLAN IP:port.
    The edge agent pulls this table; TLS is a wildcard cert at the edge."""

    __tablename__ = "http_routes"

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("instances.id"), index=True)
    hostname: Mapped[str] = mapped_column(String(255), unique=True)  # <label>.<base domain> or custom domain
    target_port: Mapped[int] = mapped_column(Integer, default=80)
    kind: Mapped[str] = mapped_column(String(10), default="system")  # system (<label>.<base domain>) | custom
    # active = served by the edge; pending = custom domain whose DNS doesn't point at us yet
    status: Mapped[str] = mapped_column(String(10), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    instance: Mapped["Instance"] = relationship(back_populates="http_routes")


class EdgeMapping(Base):
    """Raw TCP/UDP ingress (SSH, game servers, ...): public edge-IP:port -> tenant IP:port."""

    __tablename__ = "edge_mappings"
    __table_args__ = (UniqueConstraint("protocol", "public_port"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("instances.id"), index=True)
    protocol: Mapped[str] = mapped_column(String(3))  # tcp | udp
    public_port: Mapped[int] = mapped_column(Integer)
    target_port: Mapped[int] = mapped_column(Integer)
    # system = platform-managed (SSH forward, image-declared game ports; not user-removable),
    # user = opened from the Ports card / API (removable, excluded from Connect/players)
    source: Mapped[str] = mapped_column(String(6), default="system", server_default="system")
    # cloud firewall: comma-separated IPv4 CIDRs allowed to connect; NULL = anyone. Enforced on
    # the edge (ufw rules per source) and, for SSH, by the gateway's jump too.
    allow_from: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    instance: Mapped["Instance"] = relationship(back_populates="edge_mappings")


class Tunnel(Base):
    """A member-named public URL (<name>.<base domain>) for a port on the member's own
    machine: the edge terminates HTTPS and proxies to `port` on its loopback, where the SSH
    gateway listens while the member's `ssh -R` is attached (edge/warpyard-gateway.py)."""

    __tablename__ = "tunnels"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(63), unique=True, index=True)
    port: Mapped[int] = mapped_column(Integer, unique=True)  # loopback port on the edge
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship()


class StaticSite(Base):
    """A site with no server behind it: files a member uploaded, served by the edge at
    <name>.<base domain>. The packed bundle lives in `StaticSiteBlob` so listing never loads it."""

    __tablename__ = "static_sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(63), unique=True, index=True)
    sha256: Mapped[str] = mapped_column(String(64))  # of the packed bundle; the edge's version key
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)  # unpacked
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship()
    blob: Mapped["StaticSiteBlob"] = relationship(back_populates="site", cascade="all, delete-orphan", uselist=False)
    # earlier bundles, newest first (service.publish_site keeps a few; rollback_site swaps one back in)
    versions: Mapped[list["StaticSiteVersion"]] = relationship(
        back_populates="site", cascade="all, delete-orphan", order_by="StaticSiteVersion.id.desc()"
    )


class StaticSiteBlob(Base):
    __tablename__ = "static_site_blobs"

    site_id: Mapped[int] = mapped_column(ForeignKey("static_sites.id"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)

    site: Mapped["StaticSite"] = relationship(back_populates="blob")


class StaticSiteVersion(Base):
    """An earlier bundle of a static site, kept so a bad publish can be undone. The current
    bundle stays in StaticSite/StaticSiteBlob, where the edge reads it; rows here are only
    what came before. `data` is deferred so listing versions never loads the bundles."""

    __tablename__ = "static_site_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("static_sites.id", ondelete="CASCADE"), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)  # when it went live
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)

    site: Mapped["StaticSite"] = relationship(back_populates="versions")


class MaintenanceWindow(Base):
    """A scheduled maintenance window (app/maintenance.py): members are told in advance,
    changes and alerts pause while it is active, and a post-check runs when it ends."""

    __tablename__ = "maintenance_windows"

    id: Mapped[int] = mapped_column(primary_key=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    message: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(12), default="scheduled", index=True)  # scheduled|active|done|cancelled
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expected: Mapped[list | None] = mapped_column(JSON)  # ids of the servers running when it opened
    report: Mapped[dict | None] = mapped_column(JSON)  # the post-check tally
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Job(Base):
    """Postgres-backed work queue. Enqueue + instance state transition happen in one
    transaction; workers claim with FOR UPDATE SKIP LOCKED. See app/jobs/queue.py."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(64), index=True)  # e.g. instance.create
    instance_id: Mapped[int | None] = mapped_column(ForeignKey("instances.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    # queued | running | succeeded | failed (retryable, backoff pending) | dead
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    locked_by: Mapped[str | None] = mapped_column(String(64))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Event(Base):
    """Append-only audit log — every lifecycle action, reconciler finding, and
    admin intervention lands here. Never deleted, even when the instance is."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    instance_id: Mapped[int | None] = mapped_column(Integer, index=True)  # no FK: outlives the instance row
    action: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20))  # started | succeeded | failed | flagged
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GuestSample(Base):
    """One self-report from a server running the stats add-on (app/guest.py): memory in use
    (cache not counted) and the main filesystem's usage, in bytes. Pruned after
    guest.RETENTION_DAYS."""

    __tablename__ = "guest_samples"
    __table_args__ = (Index("ix_guest_samples_instance_at", "instance_id", "sampled_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(Integer)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    mem_used: Mapped[int] = mapped_column(BigInteger)
    mem_total: Mapped[int] = mapped_column(BigInteger)
    disk_used: Mapped[int | None] = mapped_column(BigInteger)
    disk_total: Mapped[int | None] = mapped_column(BigInteger)
    load1: Mapped[float | None] = mapped_column(Float)


class UsageSample(Base):
    """One reconciler-pass sample per instance (app/usage.py). netin/netout are the bytes moved
    during the interval that ended at sampled_at (a delta, 0 on the first sample after a
    counter reset); cpu is the guest's utilisation as a 0..1 fraction of its allocated cores
    (NULL while it is not running). Pruned after USAGE_RETENTION_DAYS."""

    __tablename__ = "usage_samples"

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(Integer, index=True)
    netin_bytes: Mapped[float] = mapped_column(Float)
    netout_bytes: Mapped[float] = mapped_column(Float)
    cpu: Mapped[float | None] = mapped_column(Float)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class InstanceUsage(Base):
    """Per-instance running state for usage accounting (one row per instance, app/usage.py):
    the last raw hypervisor counters (to turn the next reading into a delta), the current
    calendar month's (UTC) in/out totals, and the once-per-month alert / throttle markers
    (each holds the "YYYY-MM" it fired in, so a new month re-arms them)."""

    __tablename__ = "instance_usage"

    instance_id: Mapped[int] = mapped_column(ForeignKey("instances.id"), primary_key=True)
    last_netin: Mapped[float | None] = mapped_column(Float)
    last_netout: Mapped[float | None] = mapped_column(Float)
    last_sampled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    month: Mapped[str] = mapped_column(String(7))  # "YYYY-MM" the totals below belong to
    month_in_bytes: Mapped[float] = mapped_column(Float, default=0.0)
    month_out_bytes: Mapped[float] = mapped_column(Float, default=0.0)
    alerted_80_month: Mapped[str | None] = mapped_column(String(7))
    alerted_100_month: Mapped[str | None] = mapped_column(String(7))
    throttled_month: Mapped[str | None] = mapped_column(String(7))  # NIC currently capped for this month

    instance: Mapped["Instance"] = relationship(back_populates="usage")
