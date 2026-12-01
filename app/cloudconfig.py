"""User-supplied cloud-config at create time.

Every qemu OS image is a cloud-init image. Normally PVE generates the NoCloud user-data
itself from ciuser/sshkeys/name. A `cicustom user=` snippet REPLACES that document
entirely, so when a tenant supplies a cloud-config the control plane must reproduce the
PVE-generated part (hostname, root + SSH keys, package_upgrade) and merge the user's
mapping on top. The rendered document is written to the node's snippet storage
(app/snippets.py) as `wy-user-<vmid>.yml` and referenced from cicustom.

Network config still comes from PVE (ipconfig0/nameserver): cicustom is per-type."""

import yaml

from app.config import get_settings

MAX_USER_DATA_BYTES = 32 * 1024

# Platform-owned cloud-config keys. The user-data replaces PVE's generated document, so
# these are what keep the VM reachable (hostname, root key login). A user can't set them —
# validation rejects the document naming the offending keys.
RESERVED_KEYS = frozenset(
    {"hostname", "fqdn", "manage_etc_hosts", "ssh_authorized_keys", "disable_root", "users", "user"}
)


class CloudConfigError(ValueError):
    """The user's document was rejected; the message is safe to show to them."""


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases: a 32 KiB document with nested anchors can expand
    to gigabytes when constructed (billion laughs) — nothing in a cloud-config needs them."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases (&anchor / *ref) aren't allowed")
        return super().compose_node(parent, index)


def _load_mapping(text: str) -> dict:
    try:
        doc = yaml.load(text, Loader=_StrictLoader)  # noqa: S506  # nosec B506 — SafeLoader subclass
    except yaml.YAMLError as e:
        raise CloudConfigError(f"not valid YAML ({str(e).splitlines()[0]})") from e
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise CloudConfigError(
            "must be a `#cloud-config` YAML mapping (keys like packages:, runcmd:, write_files:), not a plain script"
        )
    return doc


def validate_user_data(text: str | None) -> str | None:
    """Normalize + validate a pasted cloud-config. Returns the text to store (None when the
    document is empty), raises CloudConfigError otherwise."""
    if text is None:
        return None
    text = text.replace("\r\n", "\n").strip()
    if not text:
        return None
    if len(text.encode("utf-8")) > MAX_USER_DATA_BYTES:
        raise CloudConfigError(f"too large (max {MAX_USER_DATA_BYTES // 1024} KiB)")
    doc = _load_mapping(text)
    if not doc:
        return None
    bad = sorted(str(k) for k in doc if str(k) in RESERVED_KEYS)
    if bad:
        raise CloudConfigError(
            "can't set platform-owned keys: "
            + ", ".join(bad)
            + " (hostname and root SSH keys are managed by Warpyard — add keys on your account instead)"
        )
    return text + "\n"


def platform_user_data(hostname: str, ssh_keys: str) -> dict:
    """What PVE generates for a tenant VM today (verified with `qm cloudinit dump <vmid> user`
    on the node): short hostname (no search domain, so fqdn == hostname), /etc/hosts managed,
    ciuser root with the owner's keys, no forced password change, package_upgrade."""
    short = hostname.split(".")[0]
    return {
        "hostname": short,
        "manage_etc_hosts": True,
        "fqdn": short,
        "user": "root",
        "disable_root": False,
        "ssh_authorized_keys": [k.strip() for k in ssh_keys.splitlines() if k.strip()],
        "chpasswd": {"expire": False},
        "package_upgrade": True,
    }


def deep_merge(base: dict, over: dict) -> dict:
    """Merge `over` onto `base`: dicts merge recursively, lists append, scalars from `over`
    win. Platform keys are stripped from the user side before this is called, so the
    platform document always wins for those."""
    out = dict(base)
    for k, v in over.items():
        cur = out.get(k)
        if isinstance(cur, dict) and isinstance(v, dict):
            out[k] = deep_merge(cur, v)
        elif isinstance(cur, list) and isinstance(v, list):
            out[k] = cur + v
        else:
            out[k] = v
    return out


def render_user_data(hostname: str, ssh_keys: str, user_data: str | None) -> str:
    """The complete NoCloud user-data for a VM: platform document + the user's mapping."""
    base = platform_user_data(hostname, ssh_keys)
    user = _load_mapping(user_data) if user_data else {}
    merged = deep_merge(base, {k: v for k, v in user.items() if str(k) not in RESERVED_KEYS})
    body = yaml.safe_dump(merged, sort_keys=False, default_flow_style=False, allow_unicode=True, width=4096)
    return "#cloud-config\n" + body


def snippet_name(vmid: int) -> str:
    return f"wy-user-{int(vmid)}.yml"


def cicustom(vmid: int, *, user_data: bool, tls: bool) -> str | None:
    """The VM's cicustom value: our user-data snippet (when the tenant supplied one) plus the
    TLS vendor snippet (when end-to-end TLS is on). PVE takes a comma-separated list."""
    s = get_settings()
    parts = []
    if user_data:
        parts.append(f"user={s.SNIPPET_STORAGE}:snippets/{snippet_name(vmid)}")
    if tls and s.TLS_SNIPPET:
        parts.append(s.TLS_SNIPPET)
    return ",".join(parts) or None
