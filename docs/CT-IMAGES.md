# LXC container images

Containers are the platform's lightweight instance type: they provision from an
**ostemplate tarball** (`pct create`, ~10s) instead of cloning a template VM, boot in
seconds, and only consume the memory they actually use. The trade-off is a **shared host
kernel** — weaker isolation than KVM — which the create page states plainly.

## How a container differs from a VM in this codebase

| | VM (qemu) | Container (lxc) |
|---|---|---|
| Image source | `Image.template_vmid` golden template, cloned | `Image.ostemplate` tarball in `local:vztmpl/` |
| Injection | cloud-init (keys/IP/hostname) | `pct create` params — no cloud-init exists |
| End-to-end TLS | yes (vendor snippet) | **no** — edge always terminates (`service.VIRT_CAPS`) |
| Encrypted at rest | full clone onto vmpool-enc (~1min) | rootfs created on vmpool-enc directly (no extra time) |
| Disk key | `scsi0` | `rootfs` |
| Swap | inside guest disk | **always 0** — CT swap is HOST swap and would leak encrypted-container memory to unencrypted disk |
| Console | noVNC → qemu vncproxy, autologin baked in template | noVNC → lxc vncproxy, getty autologin baked in template |
| Fork-bomb guard | n/a (own kernel) | node-wide `lxc.cgroup2.pids.max = 4096` (`/usr/share/lxc/config/common.conf.d/02-warpyard.conf`; enforced on the host-side cgroup `/sys/fs/cgroup/lxc/<vmid>/pids.max` — the inner `ns` cgroup still shows "max") |
| IO limits | per-disk iops caps possible | **none** (ZFS rootfs has no PVE IO knob) — steer IO-heavy workloads to VMs |

Security posture: `unprivileged=1` always, `features=nesting=1` only (Docker/systemd need
it; it relaxes the apparmor profile — an accepted, stated trade-off). Never privileged,
never keyctl/fuse. The real residual risk is userns-reachable kernel LPEs from a
*compromised* tenant workload → **apply PVE kernel updates promptly**.

Docker works out of the box (ZFS 2.4 native overlayfs; verified with a compose stack).

## Building / rebuilding a golden template

```bash
# on the tenant hypervisor, as root
pveam update && pveam download local ubuntu-24.04-standard_24.04-2_amd64.tar.zst
deploy/ct-image/build-ct-template.sh ubuntu-24.04-standard_24.04-2_amd64.tar.zst wy-ubuntu-24.04-ct
```

The script clones a scratch CT from stock, bakes sshd (key-only root) + curl + console
autologin, strips machine-id/host keys (PVE mints fresh ones per container at create),
and tars the rootfs to `local:vztmpl/<name>.tar.zst`. Rebuild = re-run (overwrites);
running containers are unaffected (the tarball is only read at create).

## Registering an image

Images live in the DB: `virt="lxc"`, `ostemplate="local:vztmpl/wy-<name>.tar.zst"`,
`template_vmid=0`, `min_disk_gb=8`, `category="os"`. See `scripts/seed_dev.py` for the
canonical rows. Follow the catalog practice: register, verify a live create end-to-end,
only then flip `status="active"`.

## PVE permissions (one-time, documented in PVE-SETUP.md)

- role `WYTmplRead` = `Datastore.Audit`, ACL'd on `/storage/local` for `warpyard@pve`
  **and** `warpyard@pve!config` (token perms = intersection with user ACL — grant both).
  This lets the config token read `local:vztmpl/*` as the create source.
- `features=nesting=1` on an **unprivileged** CT is the one feature a non-root token may
  set (needs VM.Allocate, which WYConfig has). Anything else in `features` will 403.

## Live gotchas (hit during rollout, all fixed)

- **Ostemplates must be uid-0 based** — package from a *privileged* scratch CT. An
  unprivileged CT's rootfs bakes shifted uids (100000+) into the tarball; tenant creates
  then re-shift them out of range and tar dies ("Invalid argument").
- **Strip device nodes before packaging** (`find -type c -o -type b -delete`) — mknod is
  forbidden in the user namespace the unprivileged create extracts in (postfix's chroot
  dev/random killed the whole create).
- **The scratch build CT needs nesting=1** even privileged — systemd 255 (Ubuntu 24.04)
  won't bring networkd up without it (no IP, apt dead).
- **CT restore from PBS must pass `storage`** — PVE defaults to `local`, which has no
  rootdir content type here.
- **Encrypted storage: the `vmpool/enc` dataset needs a real mountpoint** — it was created
  `mountpoint=none` (fine for VM zvols) but CT subvols inherit it and fail to mount
  ("no mountpoint set"). Fixed live: `zfs set mountpoint=/vmpool/enc vmpool/enc` +
  `pvesm set vmpool-enc --mountpoint /vmpool/enc`. Harmless to zvols.
- **A destroyed/never-created lxc vmid answers 403** ("Permission check failed"), not
  "does not exist" — handlers treat both as guest-gone (`_guest_gone`).
