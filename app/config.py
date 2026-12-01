import secrets
from functools import lru_cache
from urllib.parse import urlparse

from pydantic_settings import BaseSettings

SESSION_COOKIE = "__Host-session"  # dashboard session cookie name (see app/main.py for the prefix)

# Server names a member may never take. <label>.BASE_DOMAIN becomes a TLS SNI passthrough
# route on the edge, matched BEFORE the platform's own terminator — so a server named `app`
# or `mcp` would hijack the control plane's TLS stream. Every hostname in edge/Caddyfile is
# here plus the usual infrastructure names; ops extend it without a deploy via
# RESERVED_LABELS_EXTRA. The edge agent carries the platform-host floor of this list itself
# (PLATFORM_SUBDOMAINS in edge/warpyard-edge-agent.py, stdlib-only) — keep the two in sync.
PLATFORM_SUBDOMAINS = frozenset({"app", "mcp", "edge", "www", "status", "ssh", "tunnel"})
RESERVED_LABELS = PLATFORM_SUBDOMAINS | frozenset(
    {
        "gpu",
        "account",
        "accounts",
        "admin",
        "analytics",
        "api",
        "auth",
        "billing",
        "btc",
        "cdn",
        "console",
        "dashboard",
        "docs",
        "git",
        "gitlab",
        "help",
        "id",
        "imap",
        "localhost",
        "login",
        "mail",
        "mempool",
        "ns",
        "ns1",
        "ns2",
        "oauth",
        "pay",
        "payments",
        "preview",
        "root",
        "secure",
        "security",
        "signin",
        "signup",
        "sites",
        "smtp",
        "ssh",
        "sso",
        "static",
        "status",
        "support",
        "tunnel",
        "verify",
        "vpn",
        "wake",
        "warpyard",
        "webmail",
    }
)


class Settings(BaseSettings):
    """All deployment-specific values live here and are overridden via `.env`
    (see `.env.example` for a fully annotated copy). Defaults below are
    placeholders — a real deployment sets at minimum: BASE_DOMAIN, PUBLIC_URL,
    MCP_URL, the PROXMOX_* block, the tenant-network block, and the EDGE_* block.
    """

    DATABASE_URL: str = "sqlite:///./warpyard.db"

    # Signs session cookies AND password-reset tokens. Set it in prod; when unset, a
    # random per-process secret is used (fine for dev — restarts log everyone out and
    # void outstanding reset links).
    SESSION_SECRET: str = ""

    # Account lockout (app/lockout.py): LOCKOUT_THRESHOLD wrong passwords (or 2FA codes) within
    # LOCKOUT_WINDOW_MIN minutes lock the ACCOUNT for LOCKOUT_MINUTES, on top of the per-IP
    # login throttle in app/ratelimit.py. The owner is emailed once per lock; admins can unlock
    # early from the person page.
    LOCKOUT_THRESHOLD: int = 5
    LOCKOUT_WINDOW_MIN: int = 15
    LOCKOUT_MINUTES: int = 15

    # Product
    BASE_DOMAIN: str = "example.com"  # tenant services live at <label>.BASE_DOMAIN
    PUBLIC_URL: str = "https://app.example.com"  # public dashboard URL (for invite links etc.)
    CONTACT_EMAIL: str = "admin@example.com"  # who members write to about invites / access (rendered as mailto)
    MCP_URL: str = "https://mcp.example.com"  # public MCP resource-server URL (AI clients add this)
    CONTACT_EMAIL: str = "admin@example.com"  # who members email when the platform says "ask the admin"
    # Dev-only design gallery (/_design and its mock pages, app/routes/design.py): 404 unless set
    DESIGN_GALLERY: bool = False

    # Proxmox — privilege-split API tokens, all scoped to the tenant pool only.
    # power: VM.PowerMgmt | config: VM.Clone/VM.Config.*/VM.Allocate | console: VM.Console
    # See docs/PVE-SETUP.md for creating the user, roles, and tokens.
    PROXMOX_API_URL: str = "https://proxmox.example.com:8006"
    PROXMOX_NODE: str = "pve"
    PROXMOX_POOL: str = "tenants"
    PROXMOX_VERIFY_TLS: bool = False  # most homelab PVE hosts run a self-signed cert
    PROXMOX_TOKEN_POWER: str = ""  # "user@pve!tokenid=uuid"
    PROXMOX_TOKEN_CONFIG: str = ""
    PROXMOX_TOKEN_CONSOLE: str = ""
    PROXMOX_TOKEN_BACKUP: str = ""  # VM.Backup + Datastore.AllocateSpace/Audit (vzdump + restore)

    # Backups: nightly vzdump to a Proxmox Backup Server datastore (its size IS the
    # tenant quota; retention/GC/verify are PBS-side jobs the PVE token can't touch).
    # Restores go through the same backup token. Leave PBS_TOKEN empty to run
    # without off-host backups entirely.
    BACKUP_STORAGE: str = "warpyard-pbs"  # PVE storage entry on the node
    BACKUP_HOUR_UTC: int = 8  # schedule nightly backups before your PBS GC window
    # PBS API, used ONLY to forget a destroyed server's backup group (same auth-id that owns
    # the groups; PBS lets Datastore.Backup remove own snapshots). Empty = orphan groups
    # linger until manually forgotten (prune still caps them).
    PBS_API_URL: str = "https://pbs.example.com:8007"
    PBS_DATASTORE: str = "warpyard"
    PBS_VERIFY_TLS: bool = False
    PBS_TOKEN: str = ""  # "user@pbs!tokenid:uuid"

    # Tenant network: an isolated VLAN with no route to your LAN. Your router/firewall
    # should enforce: no traffic to RFC1918, no outbound :25, allow internet egress.
    # See docs/NETWORK.md for the reference layout.
    TENANT_BRIDGE: str = "vmbr0"
    TENANT_VLAN_TAG: int = 66
    TENANT_GATEWAY: str = "10.66.0.1"
    TENANT_NAMESERVERS: str = "1.1.1.1 8.8.8.8"  # public DNS — tenants can't reach LAN DNS by design
    # Per-VM firewall default-denies inbound; only these may reach a tenant (so tenants on
    # the shared VLAN can't reach each other at L2). Edge = ingress; control plane = readiness.
    EDGE_WG_IP: str = "10.10.66.2"
    CONTROL_PLANE_IP: str = ""  # this machine's IP as seen from the tenant VLAN
    TENANT_VMID_MIN: int = 90000  # tenant VMs live in a dedicated vmid range
    TENANT_VMID_MAX: int = 99999
    # "Save server as image": private templates a member can keep (each is a full disk copy
    # on TENANT_STORAGE, so this is a disk-quota knob as much as a feature cap)
    MAX_PRIVATE_IMAGES: int = 3

    # Linked clones (ZFS copy-on-write) provision in seconds vs a full 10GB copy.
    # Trade-off: clones depend on the template disk, so templates must never be deleted.
    CLONE_FULL: bool = False
    # tenant disks are cloned onto this storage; point it at a ZFS-native-encrypted
    # dataset to offer at-rest encryption (requires a full clone — the encryption
    # boundary can't be crossed by a linked clone).
    TENANT_STORAGE: str = "local-zfs"
    # unencrypted LXC rootfs storage (encrypted containers use TENANT_STORAGE — for CTs
    # there's no clone involved, so encryption costs nothing extra at create time)
    CT_STORAGE: str = "vmpool"

    # Safety snapshots: before resize / restore / scheduled restart the worker takes a disk-only
    # snapshot named wy-auto-<action>-<stamp> (docs/SNAPSHOTS.md); only the newest N per guest
    # are kept. User-created snapshots are never pruned. Per-server opt-out: Instance.auto_snapshots.
    AUTO_SNAPSHOT_KEEP: int = 3

    # Host-aware admission control (app/capacity.py): a create/upsize is refused when the
    # committed RAM/vCPU of every live instance plus the new plan would exceed the node.
    # Committed = plan sizes, not live usage (a guest may use its whole plan at any time).
    RAM_OVERCOMMIT: float = 1.0  # RAM is never oversold: a swapping host hurts every tenant
    VCPU_OVERCOMMIT: float = 3.0  # vCPUs time-share fine at typical tenant load
    HOST_RAM_RESERVE_GB: int = 48  # host OS + ZFS ARC headroom, never handed to guests
    # Disk: real pool fill (thin clones + auto-snapshots grow after create) + the new disk must
    # stay under this fraction. POOL_STORAGE = the PVE storage on the tenant zpool's ROOT
    # dataset, so its used/total cover every child (vmpool-enc too). Grafana alerts at 80%.
    POOL_STORAGE: str = "vmpool"
    DISK_MAX_FILL: float = 0.85

    # Worker
    WORKER_POLL_SECONDS: float = 2.0
    JOB_MAX_ATTEMPTS: int = 5
    WORKER_ID: str = ""
    # Periodic sweeps (nightly backups/restarts, domain rechecks, auto-sleep) run on ONE
    # instance: unset = auto (WORKER_ID empty or "1"); force with true/false.
    WORKER_SWEEPS: bool | None = None

    # Edge (a small public VPS running Caddy + WireGuard). The edge agent pulls its
    # routing table from this control plane — this is just the shared-secret for that pull.
    EDGE_SYNC_TOKEN: str = ""
    EDGE_HOST: str = "edge.example.com"  # public name of the edge (SSH/TCP forwards land here)
    EDGE_IP: str = ""  # edge public IP — custom domains must resolve here (DNS pre-check)
    MAX_CUSTOM_DOMAINS: int = 5  # per instance
    # public DNS-over-HTTPS resolver for the custom-domain check (by IP: no resolver needed to
    # reach it, and the LAN resolver's negative cache is out of the picture). "" = system resolver.
    DNS_DOH_URL: str = "https://1.1.1.1/dns-query"
    # servers created before this date carry the old tenant-TLS script, which only knows the
    # server's own name: their Domains tab shows the one-time update command (YYYY-MM-DD, UTC)
    DOMAIN_SYNC_SINCE: str = "2026-11-19"
    RESERVED_LABELS_EXTRA: str = ""  # comma-separated extra reserved server names (see RESERVED_LABELS)
    SSH_FORWARD_BASE: int = 2200  # a VM's SSH port on the edge = SSH_FORWARD_BASE + instance.id
    GAME_FORWARD_BASE: int = 30000  # game port j on the edge = GAME_FORWARD_BASE + instance.id*4 + j (<=4/vm)
    USER_FORWARD_BASE: int = 40000  # self-serve ports live in [BASE, BASE+9999], next-free allocation
    MAX_USER_PORTS: int = 4  # per server — bounds the raw-listener surface on the edge
    # SSH gateway on the edge (edge/warpyard-gateway.py): jump host for servers + tunnels.
    # Hosts are plain names under BASE_DOMAIN (the wildcard record points them at the edge).
    GATEWAY_ENABLED: bool = True
    GATEWAY_PORT: int = 2222
    # tunnels: a member-named <name>.<base domain> the edge proxies to a loopback port the
    # gateway listens on while the member's `ssh -R` is attached
    TUNNEL_PORT_BASE: int = 21000  # loopback band on the edge: [BASE, BASE + COUNT)
    TUNNEL_PORT_COUNT: int = 1000
    MAX_TUNNELS: int = 3  # per member (each name costs one certificate)
    # static sites served straight from the edge's disk (app/sites.py) — a small box, so small caps
    SITES_ENABLED: bool = True
    MAX_SITES: int = 5  # per member
    SITE_MAX_BYTES: int = 25_000_000  # unpacked (and the upload itself)
    SITE_MAX_FILES: int = 1000
    # Minecraft SRV records (app/cfdns.py): a Cloudflare token scoped to DNS edit on the base
    # domain's zone. Unset = feature off, servers keep showing <name>.<base domain>:<port>.
    CF_DNS_TOKEN: str = ""
    CF_ZONE_ID: str = ""
    MAX_ALLOW_CIDRS: int = 8  # addresses/ranges on one port's allow-list
    SSH_LOGIN_USER: str = "root"  # cloud image default user the injected keys authorize
    # cloud-init vendor snippet (on the PVE node's snippet-enabled storage) that
    # self-installs Caddy on a tenant so it terminates its own HTTPS; injected on web
    # VMs so the edge stays ciphertext-only. See docs/NETWORK.md (end-to-end TLS).
    TLS_SNIPPET: str = "vendor=local:snippets/wy-tls.yml"
    # User cloud-config (docs/CLOUD-CONFIG.md): the rendered user-data snippet
    # `wy-user-<vmid>.yml` lives on this snippet-enabled storage and is referenced as
    # `user=<SNIPPET_STORAGE>:snippets/...` in cicustom. PVE's upload API can't take snippets,
    # so the worker writes it over SSH with a dedicated forced-command key
    # (deploy/snippets/wy-snippet on the node). ~ expands to the service user's home.
    SNIPPET_STORAGE: str = "local"
    SNIPPET_SSH_HOST: str = ""
    SNIPPET_SSH_USER: str = "root"
    SNIPPET_SSH_KEY: str = "~/.ssh/wy-snippet"

    # Auto-sleep idle thresholds (per-server opt-in, evaluated hourly by the worker over the
    # last autosleep_days of hypervisor RRD data). Net = average in+out bytes/sec (SSH keepalives
    # and uptime checks stay well under 2 KiB/s); CPU = max sampled % over the window.
    AUTOSLEEP_NET_BPS: float = 2048.0
    AUTOSLEEP_CPU_PCT: float = 10.0

    # Usage accounting (app/usage.py, docs/USAGE.md) — sampled by the reconciler pass every
    # RECONCILER_INTERVAL_SECONDS (the systemd timer cadence; only used to size the CPU window).
    RECONCILER_INTERVAL_SECONDS: int = 120
    # Monthly transfer (in + out) against Plan.transfer_gb: owner + admins are emailed once per
    # month at 80% and at 100%. At 100% the action is "alert" (email only) or "throttle" (drop the
    # NIC rate to TRANSFER_THROTTLE_MBPS until the 1st of the next month, then restore the plan rate).
    TRANSFER_CAP_ACTION: str = "alert"  # alert | throttle
    TRANSFER_THROTTLE_MBPS: int = 5
    # Sustained high CPU (alert only): average utilisation of the guest's allocated cores over the
    # last CPU_ALERT_HOURS >= CPU_ALERT_PCT, with at least 80% of the expected samples present.
    # One email to owner + admins, then silence for CPU_ALERT_COOLDOWN_HOURS.
    CPU_ALERT_HOURS: int = 6
    CPU_ALERT_PCT: float = 90.0
    CPU_ALERT_COOLDOWN_HOURS: int = 24

    # Transactional email (Resend). Empty token = email disabled (links still shown in the UI).
    WARPYARD_RESEND_TOKEN: str = ""
    MAIL_FROM: str = "Warpyard <invites@example.com>"  # must be on a Resend-verified domain

    # Partner provisioning (one-click monitoring accounts). Empty = the
    # "set up automatically" button is hidden; users paste their own API key instead.
    WARPYARD_POPPAPING_PARTNER_SECRET: str = ""
    # Optional uptime monitoring via PoppaPing (https://poppaping.com). Users paste
    # their own API key on the Account page; both features hide when unused.
    POPPAPING_BASE_URL: str = "https://poppaping.com"

    # Shared AI endpoint (LiteLLM on the GPU host). Empty master key = feature hidden.
    # The master key only ever lives here and on the GPU host — never in the DB. Keys are
    # minted with an explicit models allowlist (lockdown invariant) + rpm/parallel caps:
    # one 2080 Ti serves everyone, so per-key limits are the whole capacity story.
    AIHUB_URL: str = ""
    AIHUB_MASTER_KEY: str = ""
    AIHUB_PUBLIC_URL: str = ""
    AIHUB_MODELS: str = "qwen3-8b"  # comma-separated
    AIHUB_RPM_LIMIT: int = 30
    AIHUB_MAX_PARALLEL: int = 2

    def aihub_models(self) -> list[str]:
        return [m.strip() for m in self.AIHUB_MODELS.split(",") if m.strip()]

    def reserved_labels(self) -> frozenset[str]:
        """RESERVED_LABELS + RESERVED_LABELS_EXTRA + the first label of every platform URL
        under BASE_DOMAIN (so a re-pointed PUBLIC_URL / MCP_URL / EDGE_HOST is covered too)."""
        extra = {x.strip().lower() for x in self.RESERVED_LABELS_EXTRA.split(",") if x.strip()}
        base = self.BASE_DOMAIN.lower()
        for url in (self.PUBLIC_URL, self.MCP_URL, self.AIHUB_PUBLIC_URL, f"https://{self.EDGE_HOST}"):
            host = (urlparse(url).hostname or "").lower()
            if host.endswith("." + base):
                extra.add(host[: -len(base) - 1].split(".")[-1])
        return RESERVED_LABELS | frozenset(extra)

    @property
    def gateway_host(self) -> str:
        return f"ssh.{self.BASE_DOMAIN}"

    @property
    def status_url(self) -> str:
        return f"https://status.{self.BASE_DOMAIN}"

    @property
    def tunnel_host(self) -> str:
        return f"tunnel.{self.BASE_DOMAIN}"

    model_config = {"env_file": ".env", "extra": "ignore"}


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def session_secret() -> str:
    """The signing secret for sessions and reset tokens — SESSION_SECRET, or one
    random per-process value shared by every consumer (never a hardcoded constant)."""
    return get_settings().SESSION_SECRET or secrets.token_hex(32)
