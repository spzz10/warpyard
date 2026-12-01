"""Thin Proxmox VE API client with privilege-split tokens.

Three tokens, all scoped to the tenant pool (created on the PVE node at setup — see docs/PVE-SETUP.md):
  power   — VM.PowerMgmt only (start/stop/reboot)
  config  — VM.Clone, VM.Config.*, VM.Allocate (create/rebuild/resize/destroy)
  console — VM.Console only (vncproxy tickets)

A leak of any one token limits the blast radius; none can touch storage/net
definitions or non-pool VMs. The only Sys.* privilege anywhere is the power
token's WYNodeAudit (Sys.Audit + Datastore.Audit, read-only) so the admin Host
page can read node metrics and storage usage.
"""

import time

import httpx

from app.config import get_settings


class ProxmoxError(Exception):
    pass


class ProxmoxClient:
    def __init__(self, role: str = "config"):
        s = get_settings()
        token = {
            "power": s.PROXMOX_TOKEN_POWER,
            "config": s.PROXMOX_TOKEN_CONFIG,
            "console": s.PROXMOX_TOKEN_CONSOLE,
            "backup": s.PROXMOX_TOKEN_BACKUP,
        }[role]
        self.node = s.PROXMOX_NODE
        self.pool = s.PROXMOX_POOL
        self._client = httpx.Client(
            base_url=f"{s.PROXMOX_API_URL}/api2/json",
            headers={"Authorization": f"PVEAPIToken={token}"},
            verify=s.PROXMOX_VERIFY_TLS,
            timeout=30.0,
        )

    def _req(self, method: str, path: str, **kwargs) -> dict:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            # transport failures (DNS, refused, timeout) surface as ProxmoxError so
            # callers that degrade gracefully on an unreachable hypervisor actually do
            raise ProxmoxError(f"{method} {path} -> {e.__class__.__name__}: {e}") from e
        if resp.status_code >= 400:
            raise ProxmoxError(f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")
        return resp.json().get("data")

    @staticmethod
    def _seg(vt: str) -> str:
        """API path segment for a guest type: qemu (VM) or lxc (container). Every
        per-guest endpoint is identical across the two except this segment."""
        if vt not in ("qemu", "lxc"):
            raise ValueError(f"unknown virt type {vt!r}")
        return vt

    # ── read ────────────────────────────────────────────────────────────
    def vm_status(self, vmid: int, vt: str = "qemu") -> dict:
        return self._req("GET", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/status/current")

    def vm_rrddata(self, vmid: int, timeframe: str = "hour", vt: str = "qemu") -> list[dict]:
        """Metrics history (cpu/mem/net/disk) for the dashboard graphs. Readable by every
        token (VM.Audit rides along on the shared pool role); callers use 'power' as the
        least dangerous one. timeframe: hour|day|week."""
        return (
            self._req(
                "GET",
                f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/rrddata",
                params={"timeframe": timeframe, "cf": "AVERAGE"},
            )
            or []
        )

    def node_status(self) -> dict:
        """Host CPU/memory/load/uptime/versions. Needs Sys.Audit on the node (power token)."""
        return self._req("GET", f"/nodes/{self.node}/status")

    def node_rrddata(self, timeframe: str = "hour") -> list[dict]:
        """Host metrics history (cpu/iowait/load/mem/arc/net/psi). Needs Sys.Audit on the node."""
        return (
            self._req(
                "GET",
                f"/nodes/{self.node}/rrddata",
                params={"timeframe": timeframe, "cf": "AVERAGE"},
            )
            or []
        )

    def node_storage(self) -> list[dict]:
        """Per-storage usage on the node — only storages the token can Datastore.Audit."""
        return self._req("GET", f"/nodes/{self.node}/storage") or []

    def cluster_vms(self) -> list[dict]:
        """Live per-VM stats (cpu/mem/uptime/status) for every VM the token can VM.Audit —
        for the pool-scoped tokens that's exactly the tenant fleet."""
        rows = self._req("GET", "/cluster/resources", params={"type": "vm"}) or []
        return [r for r in rows if not r.get("template")]

    def pool_vmids(self) -> set[int]:
        data = self._req("GET", f"/pools/{self.pool}")
        return {m["vmid"] for m in data.get("members", []) if m.get("type") in ("qemu", "lxc")}

    def task_status(self, upid: str) -> dict:
        return self._req("GET", f"/nodes/{self.node}/tasks/{upid}/status")

    def wait_task(self, upid: str, timeout: float = 120.0) -> None:
        """Block until a PVE task finishes. Task-spawning verbs return their UPID while
        the task still holds the guest's config lock — a caller that chains verbs
        (delete snapshot -> create snapshot) races that lock unless it waits."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.task_status(upid)
            if st.get("status") == "stopped":
                if st.get("exitstatus") != "OK":
                    raise ProxmoxError(f"task {upid} failed: {st.get('exitstatus')}")
                return
            time.sleep(1)
        raise ProxmoxError(f"task {upid} timed out after {timeout:.0f}s")

    def _locked_retry_req(self, method: str, path: str, **kwargs) -> str:
        """Issue a lock-taking guest verb, riding out a briefly-held config lock.
        PVE rejects rather than queues when another task (snapshot delete, vzdump)
        holds the lock, so retry for a few seconds; then wait out our own task so
        the lock is free again by the time we return."""
        last: ProxmoxError | None = None
        for _ in range(8):
            try:
                upid = self._req(method, path, **kwargs)
                break
            except ProxmoxError as e:
                msg = str(e)
                if "is locked" not in msg and "can't lock file" not in msg:
                    raise
                last = e
                time.sleep(2)
        else:
            raise last
        self.wait_task(upid)
        return upid

    # ── config-token verbs ──────────────────────────────────────────────
    def clone(
        self,
        template_vmid: int,
        new_vmid: int,
        name: str,
        full: bool = True,
        storage: str | None = None,
        snapname: str | None = None,
    ) -> str:
        # storage= targets a full clone's disks at a specific storage (e.g. the encrypted-at-rest
        # pool). A full clone is required to cross storages / encryption boundaries.
        # snapname= copies the disks as of that snapshot — how "save server as image" gets a
        # consistent full copy of a RUNNING source without stopping it.
        data = {"newid": new_vmid, "name": name, "full": int(full), "pool": self.pool}
        if storage:
            data["storage"] = storage
        if snapname:
            data["snapname"] = snapname
        return self._req("POST", f"/nodes/{self.node}/qemu/{template_vmid}/clone", data=data)

    def vm_config(self, vmid: int, vt: str = "qemu") -> dict:
        return self._req("GET", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/config") or {}

    def make_template(self, vmid: int) -> str:
        """Convert a (stopped) VM into a template: its disks become base volumes that later
        linked clones hang off. Needs VM.Allocate on the vmid — the pool ACL covers a VM
        that was cloned INTO the pool, which is why private templates stay in the pool."""
        return self._req("POST", f"/nodes/{self.node}/qemu/{vmid}/template")

    def set_config(self, vmid: int, vt: str = "qemu", **config) -> None:
        # LXC uses PUT for config updates; qemu uses POST (async form). Same payload shape.
        method = "PUT" if vt == "lxc" else "POST"
        self._req(method, f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/config", data=config)

    # ── LXC create/config (containers provision from an ostemplate tarball; the create
    # call natively injects hostname, SSH keys, static IP and resources — the LXC
    # equivalent of clone+cloud-init) ─────────────────────────────────────
    def ct_net0(self, mac: str, ip_cidr: str, gateway: str, rate_mbps: int) -> str:
        s = get_settings()
        # name= is mandatory on the LXC endpoint. hwaddr pins the initial MAC; actual
        # anti-spoof enforcement is the firewall's macfilter+ipfilter (apply_ipfilter).
        return (
            f"name=eth0,bridge={s.TENANT_BRIDGE},hwaddr={mac},ip={ip_cidr},gw={gateway},"
            f"tag={s.TENANT_VLAN_TAG},rate={max(1, rate_mbps // 8)},firewall=1"
        )

    def create_ct(
        self,
        vmid: int,
        ostemplate: str,
        hostname: str,
        ssh_keys: str,
        net0: str,
        cores: int,
        memory_mb: int,
        disk_gb: int,
        storage: str,
    ) -> str:
        """Create an unprivileged container. swap=0 always: CT swap is HOST swap, so any
        swap would leak an encrypted-storage container's memory to unencrypted disk.
        nesting=1 so Docker/systemd work (the one feature a non-root token may set on an
        unprivileged CT). A node-wide lxc pids.max cap guards fork bombs (see PVE-SETUP)."""
        s = get_settings()
        data = {
            "vmid": vmid,
            "ostemplate": ostemplate,
            "hostname": hostname.split(".")[0],  # short name; tenants get no search domain
            "ssh-public-keys": ssh_keys,
            "net0": net0,
            "nameserver": s.TENANT_NAMESERVERS,
            "cores": cores,
            "memory": memory_mb,
            "swap": 0,
            "rootfs": f"{storage}:{disk_gb}",
            "storage": storage,
            "unprivileged": 1,
            "features": "nesting=1",
            "pool": self.pool,
        }
        return self._req("POST", f"/nodes/{self.node}/lxc", data=data)

    def restore_ct(self, vmid: int, archive: str, storage: str) -> str:
        """Restore a PBS archive OVER an existing container. Unlike qemu there is no
        'archive' param — the volid goes in ostemplate with restore=1. storage is
        mandatory: without it PVE tries 'local', which can't hold container rootfs."""
        return self._req(
            "POST",
            f"/nodes/{self.node}/lxc",
            data={"vmid": vmid, "ostemplate": archive, "restore": 1, "force": 1, "storage": storage},
        )

    def set_cloudinit(
        self,
        vmid: int,
        hostname: str,
        ssh_keys: str,
        ipconfig0: str,
        password: str | None = None,
        cicustom: str | None = None,
    ) -> None:
        # sshkeys is double-URL-encoded per PVE API quirk — httpx encodes once more on send
        from urllib.parse import quote

        s = get_settings()
        cfg = {
            "ciuser": "root",
            "sshkeys": quote(ssh_keys, safe=""),
            "ipconfig0": ipconfig0,
            "nameserver": s.TENANT_NAMESERVERS,  # LAN DNS is blocked for tenants by design
            # NO searchdomain: 'search <base domain>' + our wildcard *.<base domain>
            # wildcard made any name that doesn't resolve on the first try (e.g. Steam's CDN
            # host) fall back to <host>.<base domain> → the edge IP. Short OS hostname so cloud-init
            # doesn't re-derive it from the FQDN either. Tenants are standalone; no search domain.
            "name": hostname.split(".")[0],
        }
        if password:
            cfg["cipassword"] = password  # enables root login at the console (SSH stays key-based)
        if cicustom:
            cfg["cicustom"] = cicustom  # vendor snippet: VM self-installs Caddy for its own TLS
        self.set_config(vmid, **cfg)

    def set_nic(self, vmid: int, mac: str, rate_mbps: int) -> None:
        s = get_settings()
        # rate is MB/s in PVE; convert from Mbps. firewall=1 enables the per-VM firewall.
        # tag pins the VM onto the isolated tenant VLAN (router VLAN interface) — never the raw LAN.
        self.set_config(
            vmid,
            net0=f"virtio={mac},bridge={s.TENANT_BRIDGE},tag={s.TENANT_VLAN_TAG},"
            f"rate={max(1, rate_mbps // 8)},firewall=1",
        )

    def resize_disk(self, vmid: int, disk: str, size_gb: int, vt: str = "qemu") -> None:
        # grow-only: PVE rejects shrink, and we never offer it. LXC's disk key is "rootfs".
        self._req(
            "PUT", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/resize", data={"disk": disk, "size": f"{size_gb}G"}
        )

    def set_onboot(self, vmid: int, on: bool, vt: str = "qemu") -> None:
        """Start-at-host-boot flag. Nothing else restarts guests after the node reboots, so
        the platform keeps it equal to "this guest is meant to be running"."""
        self.set_config(vmid, vt=vt, onboot=1 if on else 0)

    def set_resources(self, vmid: int, vcpus: int, memory_mb: int, vt: str = "qemu") -> None:
        if vt == "lxc":
            # containers run on the host CPU natively (no cpu model) and never get swap
            self.set_config(vmid, vt=vt, cores=vcpus, memory=memory_mb, swap=0)
            return
        # cpu=host passes the node's real CPU through. The PVE default (kvm64) hides
        # SSE4.2/POPCNT/AVX2, so modern native binaries hang or crash on tenant VMs.
        # Safe here: single standalone node, no live-migration compatibility to keep.
        self.set_config(vmid, cores=vcpus, memory=memory_mb, cpu="host")

    def delete(self, vmid: int, vt: str = "qemu") -> str:
        return self._req(
            "DELETE",
            f"/nodes/{self.node}/{self._seg(vt)}/{vmid}",
            params={"purge": 1, "destroy-unreferenced-disks": 1},
        )

    # ── snapshots (ZFS-backed, instant point-in-time) ───────────────────
    def snapshot(self, vmid: int, name: str, description: str = "", vt: str = "qemu") -> str:
        return self._locked_retry_req(
            "POST",
            f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/snapshot",
            data={"snapname": name, "description": description},
        )

    def list_snapshots(self, vmid: int, vt: str = "qemu") -> list[dict]:
        # PVE always includes a synthetic "current" entry; the caller filters it out.
        return self._req("GET", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/snapshot") or []

    def delete_snapshot(self, vmid: int, name: str, vt: str = "qemu") -> str:
        return self._locked_retry_req("DELETE", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/snapshot/{name}")

    def rollback(self, vmid: int, name: str, vt: str = "qemu") -> str:
        return self._req("POST", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/snapshot/{name}/rollback")

    # ── backup-token verbs (PBS-backed, off-host — survives losing the hypervisor) ──
    def backup(self, vmid: int, storage: str) -> str:
        """Snapshot-mode vzdump to the PBS storage; works on a running VM."""
        return self._req(
            "POST",
            f"/nodes/{self.node}/vzdump",
            data={
                "vmid": vmid,
                "storage": storage,
                "mode": "snapshot",
                # Stamp the VM name onto the PBS snapshot (comment column) so
                # restore points stay identifiable after the guest is gone.
                "notes-template": "{{guestname}}",
            },
        )

    def list_backups(self, vmid: int, storage: str) -> list[dict]:
        return (
            self._req(
                "GET",
                f"/nodes/{self.node}/storage/{storage}/content",
                params={"content": "backup", "vmid": vmid},
            )
            or []
        )

    def restore_backup(self, vmid: int, archive: str) -> str:
        """Restore the archive OVER the existing VM (disks are replaced; config, MAC and
        firewall come back from the backup). VM.Backup suffices when the vmid exists."""
        return self._req(
            "POST",
            f"/nodes/{self.node}/qemu",
            data={"vmid": vmid, "archive": archive, "force": 1},
        )

    def _ensure_ipset(self, base: str, name: str, cidrs: set[str]) -> None:
        """Make ipset `name` contain exactly `cidrs` (create if missing, add/remove diff)."""
        names = {ips["name"] for ips in self._req("GET", f"{base}/ipset")}
        if name not in names:
            self._req("POST", f"{base}/ipset", data={"name": name})
        have = {e["cidr"] for e in (self._req("GET", f"{base}/ipset/{name}") or [])}
        for cidr in cidrs - have:
            self._req("POST", f"{base}/ipset/{name}", data={"cidr": cidr})
        for cidr in have - cidrs:
            self._req("DELETE", f"{base}/ipset/{name}/{cidr}")

    # ── anti-spoof + tenant isolation (generated — never hand-edited) ───
    def apply_ipfilter(self, vmid: int, ip: str, mac: str, peer_ips: list[str] | None = None, vt: str = "qemu") -> None:
        """Pin the VM to its allocated IP+MAC (anti-spoof) AND default-deny inbound so tenants
        on the shared VLAN can't reach each other at L2. Inbound is allowed only from: the edge
        (ingress), the control plane (readiness :22), and this owner's other servers in the
        `wy-peers` ipset (empty unless the owner enabled private networking). Cross-account is
        therefore never reachable. Idempotent."""
        s = get_settings()
        base = f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/firewall"
        self._ensure_ipset(base, "ipfilter-net0", {ip})  # anti-spoof: the VM's own source IP
        self._ensure_ipset(base, "wy-peers", set(peer_ips or []))  # same-owner peers (opt-in)

        # static inbound allow rules, idempotent by comment
        want = [
            {"comment": "wy-edge", "source": s.EDGE_WG_IP},
            {"comment": "wy-cp-readiness", "source": s.CONTROL_PLANE_IP, "proto": "tcp", "dport": "22"},
            {"comment": "wy-peers", "source": "+wy-peers"},
        ]
        have = {r.get("comment") for r in (self._req("GET", f"{base}/rules") or [])}
        for rule in want:
            if rule["comment"] not in have:
                self._req("POST", f"{base}/rules", data={"type": "in", "action": "ACCEPT", "enable": 1, **rule})

        # default-deny inbound; outbound stays open (the tenant firewall egress-filters). Established/related
        # return traffic is always allowed by PVE's stateful firewall.
        self._req(
            "PUT",
            f"{base}/options",
            data={"enable": 1, "ipfilter": 1, "macfilter": 1, "policy_in": "DROP", "policy_out": "ACCEPT"},
        )

    def set_peers(self, vmid: int, peer_ips: list[str], vt: str = "qemu") -> None:
        """Update just the same-owner peer allow-list (when the owner's fleet or their private-
        networking setting changes) without touching the rest of the firewall."""
        self._ensure_ipset(f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/firewall", "wy-peers", set(peer_ips or []))

    # ── power-token verbs ───────────────────────────────────────────────
    def start(self, vmid: int, vt: str = "qemu") -> str:
        return self._req("POST", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/status/start")

    def shutdown(self, vmid: int, timeout: int = 60, vt: str = "qemu") -> str:
        return self._req(
            "POST",
            f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/status/shutdown",
            data={"timeout": timeout, "forceStop": 1},
        )

    def stop(self, vmid: int, vt: str = "qemu") -> str:
        return self._req("POST", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/status/stop")

    def reboot(self, vmid: int, timeout: int = 60, vt: str = "qemu") -> str:
        return self._req("POST", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/status/reboot", data={"timeout": timeout})

    # ── console-token verbs ─────────────────────────────────────────────
    def vncproxy(self, vmid: int, vt: str = "qemu") -> dict:
        """Returns {ticket, port, ...}; the API layer wraps this in its own
        short-lived, user+vmid-bound, one-time ticket before it reaches a browser."""
        return self._req("POST", f"/nodes/{self.node}/{self._seg(vt)}/{vmid}/vncproxy", data={"websocket": 1})
