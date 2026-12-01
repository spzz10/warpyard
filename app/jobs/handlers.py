"""Job handlers — one per verb. Every handler is idempotent: each step checks
current Proxmox state before acting, so a retried job resumes instead of
double-applying. Handlers receive a fresh Session and commit their own outcome."""

import logging
import socket
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cloudconfig, ipam, mailer, service, states, usage
from app.config import get_settings
from app.models import EdgeMapping, Event, HttpRoute, Image, Instance, Job, Plan, User
from app.proxmox import ProxmoxClient, ProxmoxError
from app.snippets import SnippetError, SnippetStore

log = logging.getLogger(__name__)

READY_POLL_SECONDS = 5  # gap between SSH-port checks while a VM boots
READY_MAX_ATTEMPTS = 40  # ~3.5 min cap, then mark running anyway (VM is up, just slow)


def _in(seconds: int) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _event(db: Session, instance: Instance, action: str, status: str, **detail) -> None:
    db.add(Event(user_id=instance.user_id, instance_id=instance.id, action=action, status=status, detail=detail))


def _notify_admins(
    db: Session,
    verb: str,
    instance: Instance,
    *,
    vmid: int | None,
    ip: str | None = None,
    hostname: str | None = None,
) -> None:
    """Ops visibility: email every admin when a guest is created or destroyed, no matter
    which path asked for it (dashboard, API, concierge, lease reaper). Best-effort like
    all mail — a failed send never touches the job."""
    base = "@" + get_settings().BASE_DOMAIN.lower()
    for admin in db.scalars(select(User).where(User.is_admin.is_(True))):
        if admin.email.lower().endswith(base):  # system inboxes nobody reads
            continue
        mailer.send_lifecycle_notice(
            admin.email,
            verb,
            instance.label,
            instance_id=instance.id,
            vmid=vmid,
            owner=instance.user.email,
            virt=instance.virt,
            ip=ip,
            hostname=hostname,
        )


def _port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _ssh_keys_blob(instance: Instance, fallback_key: str = "") -> str:
    """cloud-init ssh_keys for a tenant: the owner's account keys, or a one-off key passed on
    create when they have none. Only the owner's keys go on the VM — the control plane keeps
    no standing root access to tenants."""
    keys = [k.public_key for k in instance.user.ssh_keys]
    if not keys and fallback_key:
        keys.append(fallback_key)
    return "\n".join(keys)


def _owner_peer_ips(instance: Instance, exclude_id: int | None = None) -> list[str]:
    """IPs of the owner's OTHER live servers — only if the owner enabled private networking.
    Cross-account servers are never included, so accounts stay isolated regardless."""
    if not instance.user.private_network:
        return []
    return [
        other.ip.address
        for other in instance.user.instances
        if other.id != (exclude_id or instance.id)
        and other.ip is not None
        and other.status not in states.TERMINAL_STATES
    ]


def sync_owner_firewalls(db: Session, user, exclude_vmid: int | None = None) -> None:
    """Re-push the same-owner peer allow-list to all of a user's live VMs. Call after a
    server is created/destroyed or the user toggles private networking. Best-effort."""
    px = ProxmoxClient("config")
    live = [i for i in user.instances if i.vmid and i.vmid != exclude_vmid and i.status not in states.TERMINAL_STATES]
    ips = [i.ip.address for i in live if i.ip] if user.private_network else []
    import contextlib

    for inst in live:
        peers = [a for a in ips if a != (inst.ip.address if inst.ip else None)]
        with contextlib.suppress(ProxmoxError):
            px.set_peers(inst.vmid, peers, vt=inst.virt)


def _wait_task(px: ProxmoxClient, upid: str, timeout: int = 300) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = px.task_status(upid)
        if st.get("status") == "stopped":
            if st.get("exitstatus") != "OK":
                raise ProxmoxError(f"task {upid} failed: {st.get('exitstatus')}")
            return
        time.sleep(2)
    raise ProxmoxError(f"task {upid} timed out after {timeout}s")  # -> provision-timeout path


def _guest_gone(e: ProxmoxError) -> bool:
    """True when a per-guest call failed because the guest no longer exists. qemu says
    'does not exist'; lxc answers 403 'Permission check failed' instead — a destroyed
    guest drops out of the pool, so the pool-scoped token can no longer even audit the
    vmid. Either way there is nothing left to stop or delete."""
    msg = str(e)
    return "does not exist" in msg or "Permission check failed" in msg


# ── automatic safety snapshots (docs/SNAPSHOTS.md) ──────────────────────────
def _auto_snapshot(db: Session, instance: Instance, action: str) -> str | None:
    """Best-effort disk-only snapshot before a disruptive action, named
    wy-auto-<action>-<YYYYmmdd-HHMM> so the API can flag it and retention can tell it from
    the user's own. PVE's snapshot default is no vmstate, so a running guest gets a
    crash-consistent disk image (no RAM). Failure is recorded and swallowed — the action the
    user asked for must never be blocked by its safety net. Afterwards the oldest automatic
    snapshots beyond AUTO_SNAPSHOT_KEEP are pruned; user snapshots are never touched."""
    if not instance.auto_snapshots or instance.vmid is None:
        return None
    px = ProxmoxClient("config")
    vt = instance.virt
    name = f"{service.AUTO_SNAPSHOT_PREFIX}{action}-{datetime.now(UTC).strftime('%Y%m%d-%H%M')}"
    try:
        # a retried job within the same minute already took this one — don't fail on the dup
        if name not in {s.get("name") for s in px.list_snapshots(instance.vmid, vt=vt)}:
            px.snapshot(instance.vmid, name, description=f"Warpyard automatic snapshot before {action}", vt=vt)
    except ProxmoxError as e:
        _event(
            db, instance, "instance.auto_snapshot", "failed", before=action, error=f"auto_snapshot failed: {e}"[:400]
        )
        db.commit()
        return None
    _event(db, instance, "instance.auto_snapshot", "succeeded", before=action, snapshot=name)
    db.commit()
    _prune_auto_snapshots(db, instance, px)
    return name


def _prune_auto_snapshots(db: Session, instance: Instance, px: ProxmoxClient) -> None:
    """Keep only the newest AUTO_SNAPSHOT_KEEP wy-auto-* snapshots on the guest. Only ever
    deletes automatic ones; best-effort like the snapshot itself."""
    keep = max(1, get_settings().AUTO_SNAPSHOT_KEEP)
    vt = instance.virt
    try:
        autos = [s for s in px.list_snapshots(instance.vmid, vt=vt) if service.is_auto_snapshot(s.get("name"))]
        autos.sort(key=service.snapshot_time)  # oldest first
        for s in autos[:-keep]:
            px.delete_snapshot(instance.vmid, s["name"], vt=vt)
    except ProxmoxError as e:
        _event(db, instance, "instance.auto_snapshot", "failed", error=f"auto_snapshot prune failed: {e}"[:400])
        db.commit()


def _drop_newer_auto_snapshots(db: Session, instance: Instance, px: ProxmoxClient, target: str) -> None:
    """ZFS can only roll back to the NEWEST snapshot (PVE refuses otherwise: "is not most
    recent snapshot"). Automatic snapshots taken since the target are exactly the state the
    user is discarding, so remove them first; anything the user created stays (the enqueue
    path already refused if one of those was newer). Raises on failure — the rollback would
    fail on the blocker anyway, and the job retry re-runs this step."""
    vt = instance.virt
    snaps = {s.get("name"): s for s in px.list_snapshots(instance.vmid, vt=vt)}
    if target not in snaps:
        return  # let rollback itself surface the real error
    target_t = service.snapshot_time(snaps[target])
    for name, s in snaps.items():
        if service.is_auto_snapshot(name) and service.snapshot_time(s) > target_t:
            px.delete_snapshot(instance.vmid, name, vt=vt)
            _event(db, instance, "instance.auto_snapshot", "succeeded", note="removed for rollback", snapshot=name)
    db.commit()


def _pick_vmid(px: ProxmoxClient, db: Session) -> int:
    s = get_settings()
    used = px.pool_vmids() | {v for (v,) in db.execute(select(Instance.vmid).where(Instance.vmid.isnot(None)))}
    # private templates share the tenant range (and pool); a save in flight may not be in the pool yet
    used |= {v for (v,) in db.execute(select(Image.template_vmid).where(Image.owner_id.isnot(None)))}
    for vmid in range(s.TENANT_VMID_MIN, s.TENANT_VMID_MAX + 1):
        if vmid not in used:
            return vmid
    raise RuntimeError("tenant vmid range exhausted")


def _provision_guest(
    px_cfg: ProxmoxClient, instance: Instance, plan: Plan, image: Image, ip, ssh_keys: str, hostname: str
) -> None:
    """Create/configure the guest for an instance (idempotent). VMs clone a golden template
    then get cloud-init/NIC/resources applied; containers are built in ONE pct-create call
    from an ostemplate tarball (LXC has no cloud-init — the create params are the injection
    mechanism). Both end pinned to their allocated IP+MAC by the guest firewall."""
    s = get_settings()
    try:
        px_cfg.vm_status(instance.vmid, vt=instance.virt)
        exists = True
    except ProxmoxError:
        exists = False

    if instance.virt == "lxc":
        if not exists:
            upid = px_cfg.create_ct(
                instance.vmid,
                ostemplate=image.ostemplate,
                hostname=hostname,
                ssh_keys=ssh_keys,
                net0=px_cfg.ct_net0(
                    mac=ip.mac,
                    ip_cidr=f"{ip.address}/{ip.prefix_len}",
                    gateway=ip.gateway,
                    rate_mbps=plan.net_mbps,
                ),
                cores=plan.vcpus,
                memory_mb=plan.memory_mb,
                disk_gb=plan.disk_gb,
                storage=s.TENANT_STORAGE if instance.encrypted else s.CT_STORAGE,
            )
            _wait_task(px_cfg, upid, timeout=600)
    else:
        if not exists:
            # linked clone (ZFS CoW) is near-instant; full copy is the slow path
            # encrypted servers full-clone onto the encrypted-at-rest storage (a linked clone
            # can't cross the encryption boundary); unencrypted use the fast linked clone
            upid = px_cfg.clone(
                image.template_vmid,
                instance.vmid,
                name=instance.label,
                full=True if instance.encrypted else s.CLONE_FULL,
                storage=s.TENANT_STORAGE if instance.encrypted else None,
            )
            _wait_task(px_cfg, upid, timeout=600)
        # user cloud-config: a `cicustom user=` snippet REPLACES PVE's generated user-data, so
        # render the whole document (platform part + the user's mapping) and put it on the
        # node BEFORE the VM starts (PVE builds the NoCloud drive at start). Re-applied on
        # rebuild by this same path; overwriting is idempotent.
        if instance.user_data:
            SnippetStore().put(
                cloudconfig.snippet_name(instance.vmid),
                cloudconfig.render_user_data(hostname, ssh_keys, instance.user_data),
            )
        # cloud-init + NIC + resources (idempotent re-applies). No root password: SSH is
        # key-based and the browser console auto-logins root (already ownership-gated).
        px_cfg.set_cloudinit(
            instance.vmid,
            hostname=hostname,
            ssh_keys=ssh_keys,
            ipconfig0=ipam.cloudinit_ipconfig(ip),
            cicustom=cloudconfig.cicustom(
                instance.vmid, user_data=bool(instance.user_data), tls=instance.tls_passthrough
            ),
        )
        px_cfg.set_nic(instance.vmid, mac=ip.mac, rate_mbps=plan.net_mbps)
        px_cfg.set_resources(instance.vmid, vcpus=plan.vcpus, memory_mb=plan.memory_mb)
        if plan.disk_gb > image.min_disk_gb:
            px_cfg.resize_disk(instance.vmid, "scsi0", plan.disk_gb)
    px_cfg.apply_ipfilter(
        instance.vmid, ip=ip.address, mac=ip.mac, peer_ips=_owner_peer_ips(instance), vt=instance.virt
    )
    usage.clear_throttle_marker(instance)  # the plan rate was just (re)applied


def _apply_nic_rate(px_cfg: ProxmoxClient, instance: Instance, rate_mbps: int) -> bool:
    """Set the guest NIC's rate limit (Mbps) — the one place both guest types are handled.
    False = nothing to apply (no IP / no guest yet)."""
    ip = instance.ip
    if ip is None or instance.vmid is None:
        return False
    if instance.virt == "lxc":
        px_cfg.set_config(
            instance.vmid,
            vt="lxc",
            net0=px_cfg.ct_net0(
                mac=ip.mac, ip_cidr=f"{ip.address}/{ip.prefix_len}", gateway=ip.gateway, rate_mbps=rate_mbps
            ),
        )
    else:
        px_cfg.set_nic(instance.vmid, mac=ip.mac, rate_mbps=rate_mbps)
    return True


def instance_nic_rate(db: Session, job: Job) -> None:
    """Usage accounting (app/usage.py): cap the NIC at the transfer-cap throttle rate, or put
    the plan rate back on the 1st of the month. payload: {rate_mbps, reason}. Idempotent —
    setting the same rate twice is a no-op on the hypervisor."""
    instance = db.get(Instance, job.instance_id)
    if instance is None or instance.status in states.TERMINAL_STATES:
        return
    rate = int(job.payload["rate_mbps"])
    reason = job.payload.get("reason", "")
    if _apply_nic_rate(ProxmoxClient("config"), instance, rate):
        _event(db, instance, "instance.nic_rate", "succeeded", rate_mbps=rate, reason=reason)
    db.commit()


def instance_create(db: Session, job: Job) -> None:
    s = get_settings()
    instance = db.get(Instance, job.instance_id)
    plan = db.get(Plan, instance.plan_id)
    image = db.get(Image, instance.image_id)
    px_cfg = ProxmoxClient("config")
    px_pow = ProxmoxClient("power")

    # 1. vmid (skip if already assigned on a previous attempt)
    if instance.vmid is None:
        instance.vmid = _pick_vmid(px_cfg, db)
        db.commit()
    hostname = f"{instance.label}.{s.BASE_DOMAIN}"

    # 2. IP + guest provisioning + anti-spoof (all idempotent re-applies)
    ip = ipam.allocate(db, instance)
    ssh_keys = _ssh_keys_blob(instance, job.payload.get("ssh_key", ""))
    _provision_guest(px_cfg, instance, plan, image, ip, ssh_keys, hostname)
    instance.hostname = hostname
    db.commit()

    # 3a. default web route — every server is reachable at <label>.<base domain>:80 out of
    # the box (the edge picks it up once the IP is assigned). Users can add more later.
    if not any(r.hostname == hostname for r in instance.http_routes):
        db.add(HttpRoute(instance_id=instance.id, hostname=hostname, target_port=80))

    # 3b. SSH forward — the VM has no public IP (isolated VLAN), so publish an SSH port
    # on the edge: ssh -p <2200+id> user@edge. Deterministic port keeps it stable.
    if not any(m.protocol == "tcp" and m.target_port == 22 for m in instance.edge_mappings):
        db.add(
            EdgeMapping(
                instance_id=instance.id,
                protocol="tcp",
                public_port=s.SSH_FORWARD_BASE + instance.id,
                target_port=22,
            )
        )

    # 3c. raw L4 forwards declared by the image (game/app ports, e.g. Minecraft tcp:25565) →
    # published on the edge next to the SSH forward. Deterministic public ports keep them stable.
    for idx, (proto, port) in enumerate(service.parse_ports(image.ports)):
        if not any(m.protocol == proto and m.target_port == port for m in instance.edge_mappings):
            db.add(
                EdgeMapping(
                    instance_id=instance.id,
                    protocol=proto,
                    public_port=s.GAME_FORWARD_BASE + instance.id * 4 + idx,
                    target_port=port,
                )
            )

    # 4. boot, then hand off to the readiness poller — the instance stays "booting" (so the
    # console is gated and the user isn't shown boot spam) until the OS answers on SSH.
    if px_pow.vm_status(instance.vmid, vt=instance.virt).get("status") != "running":
        px_pow.start(instance.vmid, vt=instance.virt)
    _sync_onboot(instance, True)
    states.transition(instance, states.BOOTING)
    db.add(Job(type="instance.await_ready", instance_id=instance.id, run_after=_in(6)))
    _event(db, instance, "instance.create", "succeeded", vmid=instance.vmid, ip=ip.address, hostname=hostname)
    db.commit()
    _notify_admins(db, "created", instance, vmid=instance.vmid, ip=ip.address, hostname=hostname)
    # let the owner's other servers learn about this new peer (if private networking is on)
    sync_owner_firewalls(db, instance.user, exclude_vmid=instance.vmid)


def instance_await_ready(db: Session, job: Job) -> None:
    """Non-blocking readiness poll: probe the VM's SSH port; flip booting->running when it
    answers. If not yet up, re-schedule itself with a delay (doesn't hold the worker) up to
    a cap, then mark running regardless so it never gets stuck."""
    instance = db.get(Instance, job.instance_id)
    if instance is None or instance.status != states.BOOTING:
        return  # already moved on (stopped/destroyed/etc.)
    if instance.ip and _port_open(instance.ip.address, 22):
        states.transition(instance, states.RUNNING)
        instance.slept_at = None  # a wake (or rebuild from sleeping) is complete
        _event(db, instance, "instance.await_ready", "succeeded", ready=True)
        db.commit()
        # rebuild/restore/resize from a stopped server reach RUNNING here, not via
        # instance.start — un-pause a monitor the stop handler silenced
        _set_monitor_paused(instance, paused=False)
        return
    attempt = int(job.payload.get("attempt", 0)) + 1
    if attempt >= READY_MAX_ATTEMPTS:
        states.transition(instance, states.RUNNING)  # give up waiting; the VM is booted, just quiet
        instance.slept_at = None
        _event(db, instance, "instance.await_ready", "succeeded", ready=False, note="ssh probe timed out")
        db.commit()
        _set_monitor_paused(instance, paused=False)
        return
    # re-queue self (direct add bypasses the one-active-job guard, which is for user actions)
    db.add(
        Job(
            type="instance.await_ready",
            instance_id=instance.id,
            payload={"attempt": attempt},
            run_after=_in(READY_POLL_SECONDS),
        )
    )
    db.commit()


def instance_resize(db: Session, job: Job) -> None:
    """Resize to a bigger plan: stop, apply cores/mem, grow the disk (grow-only), start.
    The guest's cloud-init growpart/resizefs extends the filesystem on the next boot.
    Idempotent: each step checks live state so a retry resumes."""
    instance = db.get(Instance, job.instance_id)
    new_plan = db.get(Plan, int(job.payload["plan_id"]))
    old_disk_gb = instance.plan.disk_gb
    if instance.status != states.RESIZING:
        states.transition(instance, states.RESIZING)
        db.commit()

    vt = instance.virt
    px_cfg = ProxmoxClient("config")
    px_pow = ProxmoxClient("power")
    # power off for a clean resize (matches how Linode/DO require a reboot to resize)
    if px_pow.vm_status(instance.vmid, vt=vt).get("status") == "running":
        stop_upid = px_pow.stop(instance.vmid, vt=vt)
        _wait_task(px_pow, stop_upid, timeout=90)
    _auto_snapshot(db, instance, "resize")

    px_cfg.set_resources(instance.vmid, vcpus=new_plan.vcpus, memory_mb=new_plan.memory_mb, vt=vt)
    # keep the NIC rate limit in step with the new plan (lifts a transfer-cap throttle too: the
    # next usage pass re-applies it only if the server is still over the NEW allowance)
    _apply_nic_rate(px_cfg, instance, new_plan.net_mbps)
    usage.clear_throttle_marker(instance)
    if new_plan.disk_gb > old_disk_gb:
        # LXC resizes the rootfs filesystem directly (no cloud-init growpart needed)
        px_cfg.resize_disk(instance.vmid, "rootfs" if vt == "lxc" else "scsi0", new_plan.disk_gb, vt=vt)
    instance.plan_id = new_plan.id
    db.commit()

    px_pow.start(instance.vmid, vt=vt)
    _sync_onboot(instance, True)
    states.transition(instance, states.BOOTING)  # boots + grows the fs, then readiness -> running
    db.add(Job(type="instance.await_ready", instance_id=instance.id, run_after=_in(6)))
    _event(db, instance, "instance.resize", "succeeded", plan=new_plan.slug, disk_gb=new_plan.disk_gb)
    db.commit()


def instance_rebuild(db: Session, job: Job) -> None:
    """Wipe and reinstall from the template, keeping the same name / IP / URL / SSH port.
    Destroys the disk and re-clones fresh, re-injecting the user's keys. Idempotent.
    No automatic safety snapshot here: the guest is deleted and re-created, and a snapshot
    dies with its guest (docs/SNAPSHOTS.md) — rebuild stays irreversible by design."""
    s = get_settings()
    instance = db.get(Instance, job.instance_id)
    plan, image = instance.plan, instance.image
    px_cfg = ProxmoxClient("config")
    px_pow = ProxmoxClient("power")
    if instance.status != states.REBUILDING:
        states.transition(instance, states.REBUILDING)
        db.commit()

    # 1. destroy the current guest (keep the DB row, IP, routes, edge mappings, hostname)
    if instance.vmid is not None:
        try:
            if px_pow.vm_status(instance.vmid, vt=instance.virt).get("status") == "running":
                stop_upid = px_pow.stop(instance.vmid, vt=instance.virt)
                _wait_task(px_pow, stop_upid, timeout=90)
            # a fresh clone has no snapshots; if the disk is already the fresh clone from a
            # prior attempt we still re-provision below, so just delete + re-clone.
            upid = px_cfg.delete(instance.vmid, vt=instance.virt)
            _wait_task(px_cfg, upid)
        except ProxmoxError as e:
            if not _guest_gone(e):
                raise

    # 2+3. fresh guest on the same vmid with the existing IP/mac/hostname and current plan
    ssh_keys = _ssh_keys_blob(instance, "")
    hostname = instance.hostname or f"{instance.label}.{s.BASE_DOMAIN}"
    _provision_guest(px_cfg, instance, plan, image, instance.ip, ssh_keys, hostname)
    db.commit()

    # 4. boot -> readiness gate
    px_pow.start(instance.vmid, vt=instance.virt)
    _sync_onboot(instance, True)
    states.transition(instance, states.BOOTING)
    db.add(Job(type="instance.await_ready", instance_id=instance.id, run_after=_in(6)))
    _event(db, instance, "instance.rebuild", "succeeded", vmid=instance.vmid)
    db.commit()


def instance_rollback(db: Session, job: Job) -> None:
    """Roll the VM back to a snapshot (stop -> drop newer auto snapshots -> rollback disk ->
    start). Idempotent enough: a retry re-runs rollback (returns the disk to the same
    snapshot) and boots. No pre-rollback safety snapshot: on ZFS it would itself be the
    newest snapshot and block the rollback (docs/SNAPSHOTS.md)."""
    instance = db.get(Instance, job.instance_id)
    snapname = job.payload["snapshot"]
    vt = instance.virt
    px_cfg = ProxmoxClient("config")
    px_pow = ProxmoxClient("power")
    if instance.status != states.RESTORING:
        states.transition(instance, states.RESTORING)
        db.commit()
    if px_pow.vm_status(instance.vmid, vt=vt).get("status") == "running":
        stop_upid = px_pow.stop(instance.vmid, vt=vt)
        _wait_task(px_pow, stop_upid, timeout=90)
    _drop_newer_auto_snapshots(db, instance, px_cfg, snapname)
    upid = px_cfg.rollback(instance.vmid, snapname, vt=vt)
    _wait_task(px_cfg, upid, timeout=300)
    px_pow.start(instance.vmid, vt=vt)
    _sync_onboot(instance, True)
    states.transition(instance, states.BOOTING)
    db.add(Job(type="instance.await_ready", instance_id=instance.id, run_after=_in(6)))
    _event(db, instance, "instance.rollback", "succeeded", snapshot=snapname)
    db.commit()


def instance_backup(db: Session, job: Job) -> None:
    """Off-host backup: snapshot-mode vzdump to the PBS datastore. The VM keeps running and
    its status is untouched — the job row itself is the 'backup in progress' signal (and the
    one-active-job guard keeps power actions out of the way). Idempotent: a retry just takes
    a fresh backup, which PBS dedups against the last one."""
    s = get_settings()
    instance = db.get(Instance, job.instance_id)
    px = ProxmoxClient("backup")
    upid = px.backup(instance.vmid, s.BACKUP_STORAGE)
    _wait_task(px, upid, timeout=3600)  # first backup of a big disk is the slow path; dedup after
    instance.last_backup_at = datetime.now(UTC)
    _event(db, instance, "instance.backup", "succeeded", storage=s.BACKUP_STORAGE)
    db.commit()


def instance_restore_backup(db: Session, job: Job) -> None:
    """Restore a PBS backup OVER the instance (stop -> restore disks+config -> boot). The
    volid was ownership-checked at enqueue; re-check here anyway since the payload outlives
    that request. Idempotent: a retry re-runs the restore to the same archive."""
    instance = db.get(Instance, job.instance_id)
    volid = job.payload["volid"]
    vt = instance.virt
    # PBS group prefix: vm/<vmid> for qemu, ct/<vmid> for containers
    want = f"/{'ct' if vt == 'lxc' else 'vm'}/{instance.vmid}/"
    if want not in f"/{volid.split(':', 1)[-1]}/":
        raise RuntimeError(f"volid {volid} does not belong to guest {instance.vmid}")
    px_bak = ProxmoxClient("backup")
    px_cfg = ProxmoxClient("config")
    px_pow = ProxmoxClient("power")
    if instance.status != states.RESTORING:
        states.transition(instance, states.RESTORING)
        db.commit()
    if px_pow.vm_status(instance.vmid, vt=vt).get("status") == "running":
        stop_upid = px_pow.stop(instance.vmid, vt=vt)
        _wait_task(px_pow, stop_upid, timeout=90)
    _auto_snapshot(db, instance, "restore")
    if vt == "lxc":
        s = get_settings()
        ct_storage = s.TENANT_STORAGE if instance.encrypted else s.CT_STORAGE
        upid = px_bak.restore_ct(instance.vmid, volid, storage=ct_storage)
    else:
        upid = px_bak.restore_backup(instance.vmid, volid)
    _wait_task(px_bak, upid, timeout=1800)
    # the archive carries config+firewall from backup time; re-pin the CURRENT allocation
    # (idempotent) in case rules/peers changed since the backup was taken
    if instance.ip:
        px_cfg.apply_ipfilter(
            instance.vmid, ip=instance.ip.address, mac=instance.ip.mac, peer_ips=_owner_peer_ips(instance), vt=vt
        )
    px_pow.start(instance.vmid, vt=vt)
    _sync_onboot(instance, True)
    states.transition(instance, states.BOOTING)
    db.add(Job(type="instance.await_ready", instance_id=instance.id, run_after=_in(6)))
    _event(db, instance, "instance.restore_backup", "succeeded", volid=volid)
    db.commit()


SAVE_IMAGE_CLONE_TIMEOUT = 3600  # a full copy of a big disk is the slow path


def _image_save_cleanup(px: ProxmoxClient, image: Image, source_vmid: int, snapname: str) -> None:
    """Best-effort teardown of a failed save: the half-made VM and the temporary snapshot."""
    import contextlib

    if image.template_vmid:
        with contextlib.suppress(ProxmoxError):
            _wait_task(px, px.delete(image.template_vmid))
    with contextlib.suppress(ProxmoxError):
        px.delete_snapshot(source_vmid, snapname)


def image_save(db: Session, job: Job) -> None:
    """Save a server as a private image: full clone of the source (PVE snapshots ZFS volumes
    internally for a consistent copy) into the tenant pool on TENANT_STORAGE → strip per-instance cloud-init keys →
    convert to template → image row active. The source keeps running throughout (the clone
    reads the snapshot). Resumable: a re-run after a worker restart picks up from whatever
    already exists on the node.

    Failures are terminal for the IMAGE, never the source: this handler never raises (a dead
    job would flip the source server to `error`). Instead the image row goes `error` with the
    reason and whatever was half-made is destroyed; the user deletes it and tries again."""
    s = get_settings()
    image = db.get(Image, int(job.payload["image_id"]))
    instance = db.get(Instance, job.instance_id)
    if image is None or image.status != "building":
        return  # already settled (or deleted) — nothing to do
    px = ProxmoxClient("config")
    snapname = f"wysave{image.id}"  # deterministic so a retry reuses / cleans the same one
    try:
        if not instance or instance.vmid is None or instance.status in states.TERMINAL_STATES:
            raise RuntimeError("source server is gone")
        # 1. template vmid (skip if already assigned on a previous attempt)
        if not image.template_vmid:
            image.template_vmid = _pick_vmid(px, db)
            db.commit()
        try:
            cfg = px.vm_config(image.template_vmid)
            exists = True
        except ProxmoxError as e:
            if not _guest_gone(e):
                raise
            cfg, exists = {}, False
        # 2. full copy of the running/stopped source. PVE does this consistently on ZFS by
        # itself; cloning FROM a named snapshot is refused when the guest has a cloud-init
        # drive ("Full clone feature is not supported for a snapshot of ... (ide2)").
        if not exists:
            upid = px.clone(
                instance.vmid,
                image.template_vmid,
                name=f"tpl-{image.slug}",
                full=True,
                storage=s.TENANT_STORAGE,
            )
            _wait_task(px, upid, timeout=SAVE_IMAGE_CLONE_TIMEOUT)
        if not cfg.get("template"):
            # 3. drop what belongs to the SOURCE instance; provisioning re-injects per server
            px.set_config(image.template_vmid, delete="ipconfig0,sshkeys,cicustom,cipassword,searchdomain")
            # 4. template it — the disk becomes a base volume for linked clones
            _wait_task(px, px.make_template(image.template_vmid))
        image.status = "active"
        image.error = None
        _event(db, instance, "image.save", "succeeded", image=image.slug, template_vmid=image.template_vmid)
        db.commit()
    except Exception as e:  # noqa: BLE001 — see docstring: the image absorbs the failure, not the source
        db.rollback()
        image = db.get(Image, image.id)
        source_vmid = instance.vmid if instance else None
        if source_vmid:
            _image_save_cleanup(px, image, source_vmid, snapname)
        image.status = "error"
        image.error = f"{type(e).__name__}: {e}"[:500]
        image.template_vmid = 0
        if instance:
            _event(db, instance, "image.save", "failed", image=image.slug, error=image.error)
        db.commit()


def _sync_onboot(instance: Instance, running: bool) -> None:
    """Keep the hypervisor's start-at-boot flag equal to "the platform means this guest to be
    running": on after every start, off after every stop/sleep/suspend. A host reboot then
    brings back exactly the servers that were up, and a server its owner stopped stays off.
    Re-applied after each start because a rebuild, rollback or restore replaces the guest
    config. Best-effort — a config hiccup must never fail a power job (the flag only matters
    at the next host boot, and the next power action sets it again)."""
    if instance.vmid is None:
        return
    try:
        ProxmoxClient("config").set_onboot(instance.vmid, running, vt=instance.virt)
    except Exception as e:  # noqa: BLE001 — see docstring
        log.warning("onboot=%s not applied to vmid %s: %s", int(running), instance.vmid, e)


def _set_monitor_paused(instance: Instance, *, paused: bool) -> None:
    """Pause/resume the owner's PoppaPing monitor around intentional power actions so a
    deliberately stopped server doesn't fire down alerts. Best-effort — monitoring must
    never fail a power job."""
    if not (instance.poppaping_monitor_id and instance.user.poppaping_api_key):
        return
    import contextlib

    from app import poppaping

    with contextlib.suppress(Exception):
        fn = poppaping.pause_monitor if paused else poppaping.resume_monitor
        fn(instance.user.poppaping_api_key, instance.poppaping_monitor_id)


def _simple_power(verb: str, through: str, to: str, action, monitor: str | None = None):
    def handler(db: Session, job: Job) -> None:
        instance = db.get(Instance, job.instance_id)
        px = ProxmoxClient("power")
        if instance.status != through:  # first attempt sets it; retries find it set
            states.transition(instance, through)
            db.commit()
        if (job.payload or {}).get("via") == "schedule":  # nightly restart only, never a user click
            _auto_snapshot(db, instance, "restart")
        action(px, instance.vmid, instance.virt)
        _sync_onboot(instance, to == states.RUNNING)
        states.transition(instance, to)
        if to == states.RUNNING:
            instance.slept_at = None  # a user "start" on a sleeping server is a wake too
        _event(db, instance, verb, "succeeded")
        db.commit()
        if monitor:  # after commit — the power outcome is recorded regardless
            _set_monitor_paused(instance, paused=(monitor == "pause"))

    return handler


def instance_sleep(db: Session, job: Job) -> None:
    """Auto-sleep: the same graceful shutdown as instance.stop, but landing in `sleeping` so
    the edge knows a web visit may wake it (a user-stopped server never wakes by itself).
    Pauses the uptime monitor and tells the owner. Idempotent like the other power verbs."""
    instance = db.get(Instance, job.instance_id)
    px = ProxmoxClient("power")
    if instance.status != states.STOPPING:
        states.transition(instance, states.STOPPING)
        db.commit()
    px.shutdown(instance.vmid, vt=instance.virt)
    _sync_onboot(instance, False)
    states.transition(instance, states.SLEEPING)
    instance.slept_at = datetime.now(UTC)
    _event(db, instance, "instance.sleep", "succeeded", days=instance.autosleep_days)
    db.commit()
    _set_monitor_paused(instance, paused=True)
    mailer.send_server_alert(
        instance.user.email, instance.label, instance.hostname or "", "sleeping", server_id=instance.id
    )


def instance_suspend(db: Session, job: Job) -> None:
    """Admin suspension (service.admin_suspend_user): a graceful shutdown if the guest is
    running, then park it in `suspended` — a state no user verb can leave (only an admin
    unsuspend → stopped, or destroy). suspended_at is stamped by the service at enqueue time
    so the account page can show it before the worker gets here. Idempotent: a retry after
    the shutdown landed skips straight to the state flip."""
    instance = db.get(Instance, job.instance_id)
    if instance.status == states.SUSPENDED:
        return
    if instance.status == states.RUNNING and instance.vmid is not None:
        px = ProxmoxClient("power")
        if px.vm_status(instance.vmid, vt=instance.virt).get("status") == "running":
            px.shutdown(instance.vmid, vt=instance.virt)
    _sync_onboot(instance, False)
    states.transition(instance, states.SUSPENDED)
    instance.suspended_at = instance.suspended_at or datetime.now(UTC)
    _event(db, instance, "instance.suspend", "succeeded")
    db.commit()
    _set_monitor_paused(instance, paused=True)


def instance_wake(db: Session, job: Job) -> None:
    """Wake-on-visit: start the guest, then hand off to the readiness poller so the edge keeps
    serving the "waking up" page (slept_at stays set) until the OS actually answers — the
    plain start verb would flip the route while the VM is still booting. await_ready clears
    slept_at and resumes the monitor when it reaches running."""
    instance = db.get(Instance, job.instance_id)
    px = ProxmoxClient("power")
    if instance.status == states.SLEEPING:
        states.transition(instance, states.STARTING)
        db.commit()
    if instance.status != states.STARTING:
        return  # a retry after the hand-off already happened (or someone else moved it on)
    if px.vm_status(instance.vmid, vt=instance.virt).get("status") != "running":
        px.start(instance.vmid, vt=instance.virt)
    _sync_onboot(instance, True)
    states.transition(instance, states.BOOTING)
    db.add(Job(type="instance.await_ready", instance_id=instance.id, run_after=_in(6)))
    _event(db, instance, "instance.wake", "succeeded")
    db.commit()


def instance_destroy(db: Session, job: Job) -> None:
    instance = db.get(Instance, job.instance_id)
    if instance.status != states.DESTROYING:
        states.transition(instance, states.DESTROYING)
        db.commit()
    if instance.vmid is not None:
        px_cfg = ProxmoxClient("config")
        px_pow = ProxmoxClient("power")
        try:
            if px_pow.vm_status(instance.vmid, vt=instance.virt).get("status") == "running":
                stop_upid = px_pow.stop(instance.vmid, vt=instance.virt)
                _wait_task(px_pow, stop_upid, timeout=90)  # delete 500s if the guest is still running
            upid = px_cfg.delete(instance.vmid, vt=instance.virt)
            _wait_task(px_cfg, upid)
        except ProxmoxError as e:
            if not _guest_gone(e):
                raise
    # drop the user-data snippet (best-effort: an orphan is inert — only this vmid's cicustom
    # referenced it, and a future tenant on the vmid rewrites it before use)
    snippet_note = {}
    if instance.vmid is not None and instance.user_data:
        try:
            SnippetStore().remove(cloudconfig.snippet_name(instance.vmid))
        except SnippetError as e:
            snippet_note = {"snippet_cleanup": f"failed: {e}"[:200]}
    # forget the PBS backup group so a future tenant on a reused vmid can never see (or
    # restore) this tenant's data. Unconditional: backups may have been taken while the
    # add-on was on and it was switched off since. Best-effort — list_backups also hides
    # anything older than the instance.
    if instance.vmid is not None:
        from app import pbs

        pbs.forget_group(instance.vmid, backup_type="ct" if instance.virt == "lxc" else "vm")
    # best-effort: drop the PoppaPing monitor so it doesn't alert forever on a gone server
    if instance.poppaping_monitor_id and instance.user.poppaping_api_key:
        import contextlib

        from app import poppaping

        with contextlib.suppress(Exception):
            poppaping.delete_monitor(instance.user.poppaping_api_key, instance.poppaping_monitor_id)
    ipam.release(db, instance)
    for route in list(instance.http_routes):
        db.delete(route)
    for mapping in list(instance.edge_mappings):
        db.delete(mapping)
    owner = instance.user
    gone_vmid, gone_hostname = instance.vmid, instance.hostname  # capture before release for the admin notice
    instance.vmid = None
    instance.hostname = None  # release <label>.<base domain> so the name can be reused
    states.transition(instance, states.DESTROYED)
    _event(db, instance, "instance.destroy", "succeeded", **snippet_note)
    db.commit()
    _notify_admins(db, "destroyed", instance, vmid=gone_vmid, hostname=gone_hostname)
    # remaining servers drop this one from their peer allow-list
    sync_owner_firewalls(db, owner)


HANDLERS = {
    "instance.create": instance_create,
    "instance.await_ready": instance_await_ready,
    "instance.start": _simple_power(
        "instance.start", states.STARTING, states.RUNNING, lambda px, v, vt: px.start(v, vt=vt), monitor="resume"
    ),
    "instance.stop": _simple_power(
        "instance.stop", states.STOPPING, states.STOPPED, lambda px, v, vt: px.shutdown(v, vt=vt), monitor="pause"
    ),
    "instance.reboot": _simple_power(
        "instance.reboot", states.REBOOTING, states.RUNNING, lambda px, v, vt: px.reboot(v, vt=vt)
    ),
    "instance.sleep": instance_sleep,
    "instance.wake": instance_wake,
    "instance.resize": instance_resize,
    "instance.rebuild": instance_rebuild,
    "instance.rollback": instance_rollback,
    "instance.destroy": instance_destroy,
    "instance.backup": instance_backup,
    "instance.restore_backup": instance_restore_backup,
    "image.save": image_save,
    "instance.suspend": instance_suspend,
    usage.JOB_NIC_RATE: instance_nic_rate,
    # instance.unsuspend is a pure DB transition (suspended -> stopped, no hypervisor work), so
    # service.admin_unsuspend_user applies it inline rather than through a job
}
