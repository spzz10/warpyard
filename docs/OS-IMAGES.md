# OS images (plain distro templates)

Every plain-OS image is a **cloud-init golden template** on the tenant host, linked-cloned at
create time (`docs/PVE-SETUP.md` → "Golden templates"). Any distro whose upstream ships a
cloud-init image works unchanged, because the control plane only relies on:

1. **cloud-init** (NoCloud via the PVE cloud-init drive) to apply hostname, root SSH keys
   (`ciuser=root`) and the static VLAN IP;
2. **sshd on :22** — the readiness poller flips `booting → running` when it answers;
3. an **`images` row** (`category=os`, `template_vmid=<template>`).

`deploy/os-image/` makes adding a distro a one-liner:

| File | Purpose |
|---|---|
| `images.txt` | catalog: `slug\|vmid\|name\|distro\|version\|blurb\|uefi\|url` (single source of truth) |
| `build-os-template.sh` | download → `virt-customize` bake → `qm create/importdisk/template` → clone ACLs |
| `build-all.sh` | build every catalog entry whose vmid doesn't exist yet (host-side, as root) |
| `catalog.sh` | emit the SQL upsert for the rows (`STATUS=active` once verified; keeps a refreshed `template_vmid`) |
| `refresh.sh` | monthly re-download → rebuild → smoke test → repoint → retire (see "Refresh" below) |
| `warpyard-os-refresh.{service,timer}` | the schedule on the hypervisor |
| `install-host.sh` / `install-cp.sh` | sync this dir to `/root/wy-os-image` + units on pve / repoint helper + key on the control plane |
| `cp/wy-repoint-image{,-wrapper}` | control-plane `UPDATE images SET template_vmid` helper and the SSH forced-command wrapper |

Bakes are identical to the hand-built Ubuntu base (tpl 9012): serial-console autologin as
root (the browser console is ownership-gated; Alpine gets a `login -f root` inittab line
instead of a systemd drop-in), quiet cloud-init, and root key-only sshd. No packages are
installed, so the libguestfs appliance needs no network.

## Adding a distro

```bash
# on pve as root, from a checkout of deploy/os-image
echo 'nixos-25.11|9050|NixOS 25.11|nixos|25.11|…||https://…qcow2' >> images.txt
./build-all.sh nixos-25.11
# on the control plane
STATUS=deprecated ./catalog.sh nixos-25.11 | sudo -u warpyard psql warpyard   # hidden
# create a server from it, wait for `running`, ssh in as root, then:
STATUS=active     ./catalog.sh nixos-25.11 | sudo -u warpyard psql warpyard   # in the picker
```

Rules: **never reuse a vmid** (linked clones pin the template — an update gets a new vmid and
the row is repointed; `refresh.sh` does this monthly); set `uefi` to `uefi` only for UEFI-only
images (adds OVMF + an efidisk);
`min_disk_gb` is the baked 10G, provisioning grows the disk to the plan size on first boot.

## Refresh (automated, monthly)

Upstream cloud images move (rolling Arch/CentOS Stream, and even LTS images pick up kernels and
cloud-init fixes); a stale template means a long first boot doing upgrades. `refresh.sh` rebuilds
every catalog entry from a **fresh download** and swaps it in only after it has proven itself.

**Schedule:** `warpyard-os-refresh.timer` on pve — `OnCalendar=*-*-03 04:00`, `RandomizedDelaySec=1h`,
`Persistent=true` (a missed run fires at next boot). The service runs `/root/wy-os-image/refresh.sh`
at `Nice=10`/idle IO; full run ≈ 2 min per image plus downloads. Journal: `journalctl -u warpyard-os-refresh`;
detail log: `/var/log/warpyard-os-image.log`.

**Per slug the script:**

1. allocates the next never-used vmid in the refresh range **9100–9499** (never reuses one — the
   state file remembers destroyed vmids too);
2. deletes the cached `src-<file>` so the upstream image is re-downloaded;
3. builds `tpl-<slug>-<YYYYmm>` with `build-os-template.sh` (same bake + clone ACLs as a first build);
4. **smoke tests** it: linked clone → vmid **9601** (`wy-smoke`, fixed MAC, `10.66.0.248` on the tenant
   VLAN, throwaway key `/root/.ssh/wy-smoke`), boots it and requires `cloud-init status` = done/running
   with `10.66.0.248` on the NIC — over SSH when the host can route to the VLAN (pfSense does today),
   else over the serial socket (`/var/run/qemu-server/9601.serial0`, autologin prompt + the same
   commands). 9601 is always stopped and destroyed afterwards (`WY_SMOKE_MODE=ssh|serial` forces a path,
   `WY_SMOKE_TIMEOUT=180`);
5. **promotes**: `ssh -i /root/.ssh/wy-refresh admin@<cp> wy-repoint-image <slug> <vmid>` — that key is a
   forced command on the control plane (`cp/wy-repoint-image-wrapper` only accepts that exact command;
   `wy-repoint-image` validates `[a-z0-9.-]+` / a 9xxx vmid and runs the `UPDATE … WHERE category='os'`);
6. **retires** older generations: `qm destroy --purge` of everything but the newest `WY_KEEP_GENS`
   (default 1) live template for the slug, plus its intermediate `wy-<name>.qcow2` under
   `/var/lib/vz/template/iso`. A template still pinned by tenant linked clones fails to destroy — that's
   logged and retried next month. The first-generation 9040–9049 templates are retirement candidates;
   **9012/9013 never are** (the game/app/web images derive from that Ubuntu base).

Any failure (download, bake, smoke, repoint) logs loudly, destroys the half-built template, leaves the
row where it was and moves on; the run exits non-zero if any slug failed. `WY_MIN_FREE_GB` (6) skips a
slug when `/var/lib/vz` is too full.

**State file:** `/var/lib/warpyard/os-image-gen.json` — `{slug: {gens: [live vmids, last = current],
retired: [destroyed vmids]}}`. A slug's first refresh seeds `gens` with its catalog vmid (if ≥ 9040).

```bash
# on pve as root
/root/wy-os-image/refresh.sh --dry-run            # the plan: next vmids, what gets retired
/root/wy-os-image/refresh.sh alpine-3.24 arch     # refresh just these, right now
systemctl start warpyard-os-refresh.service       # the scheduled full run, by hand
# after editing deploy/os-image in a checkout (from the dev box; installs units + keys, prints the CP pubkey)
deploy/os-image/install-host.sh
deploy/os-image/install-cp.sh "<that pubkey>"     # only needed once, or after rotating the key
```

**Rolling back a bad refresh** (a template that passed the smoke test but misbehaves for tenants): repoint
the row at the previous generation and, if that vmid is gone, at any older one still listed in the state
file or rebuild it:

```bash
cat /var/lib/warpyard/os-image-gen.json           # find the previous vmid for the slug
# on the control plane
wy-repoint-image debian-13 9042
```

The previous generation is destroyed only *after* promotion and only when nothing pins it, so a rollback
target usually still exists for slugs with live tenants; set `WY_KEEP_GENS=2` in the service to always
keep one spare generation (costs one 10G template per image). Existing servers are never affected by a
refresh — a linked clone keeps its own base until the server is destroyed.

Rows repointed by a refresh survive `catalog.sh` re-runs (it keeps a `template_vmid` in 9100–9499).

## Current catalog (2026-09-02)

Ubuntu 22.04 / 24.04 / 26.04 LTS, Debian 12 / 13, Fedora 44, AlmaLinux 10, Rocky Linux 10,
CentOS Stream 10, Arch Linux (rolling), Alpine 3.24, openSUSE Leap 16 — all qemu.
Containers (`docs/CT-IMAGES.md`) are a separate list.

Not offered: **FreeBSD** (cloud images exist but `virt-customize`/`ostype l26` assumptions
don't hold — needs its own recipe), **NixOS** (no upstream cloud-init qcow2; would need a
nixos-generators build), desktop distros such as **Omarchy** (ISO installer, no cloud-init —
see the Trilium Warpyard note for the template-from-ISO plan).
