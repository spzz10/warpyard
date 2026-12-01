#!/usr/bin/env bash
# Build a Warpyard golden LXC ostemplate from a stock PVE template.
#
# Run as root on the tenant hypervisor:
#   ./build-ct-template.sh ubuntu-24.04-standard_24.04-2_amd64.tar.zst wy-ubuntu-24.04-ct
#   ./build-ct-template.sh debian-12-standard_12.12-1_amd64.tar.zst   wy-debian-12-ct
#
# What it bakes on top of stock (kept deliberately minimal — see docs/CT-IMAGES.md):
#   - openssh-server present + root key-only login (readiness probe + user SSH)
#   - curl (the add-ons one-liner needs it)
#   - getty autologin on the container console -> the browser console is an instant
#     root shell, matching the VM images (console access is already ownership-gated)
#   - fresh machine-id / no ssh host keys, so every container gets its own at create
#
# Output: /var/lib/vz/template/cache/<out_name>.tar.zst (visible as local:vztmpl/...)
set -euo pipefail

STOCK="${1:?usage: build-ct-template.sh <stock template filename> <out name>}"
OUT="${2:?usage: build-ct-template.sh <stock template filename> <out name>}"
SCRATCH_VMID="${SCRATCH_VMID:-9600}"
STORAGE="${STORAGE:-vmpool}"
CACHE=/var/lib/vz/template/cache

[ -f "$CACHE/$STOCK" ] || { echo "stock template $CACHE/$STOCK missing — pveam download local $STOCK"; exit 1; }
pct status "$SCRATCH_VMID" >/dev/null 2>&1 && { echo "scratch vmid $SCRATCH_VMID already exists — pick another via SCRATCH_VMID="; exit 1; }

echo "== creating scratch CT $SCRATCH_VMID from $STOCK"
# PRIVILEGED on purpose: an ostemplate must contain uid-0-based ownership (like the stock
# tarballs). Packaging an unprivileged CT's rootfs bakes shifted uids (100000+) into the
# archive, and tenant creates then fail — PVE maps the archive through the userns AGAIN
# (100000 -> 200000, out of range; tar exits 2). Tenants are still created unprivileged.
# Temporary NIC on the tenant VLAN for apt (same egress rules as tenants; removed by destroy).
pct create "$SCRATCH_VMID" "local:vztmpl/$STOCK" \
  --hostname wy-ct-build --unprivileged 0 --features nesting=1 \
  --rootfs "$STORAGE:8" --cores 2 --memory 2048 --swap 0 \
  --net0 "name=eth0,bridge=vmbr3,tag=66,firewall=1,ip=10.66.0.249/24,gw=10.66.0.1" \
  --nameserver "1.1.1.1 8.8.8.8"
trap 'pct stop "$SCRATCH_VMID" >/dev/null 2>&1 || true; pct destroy "$SCRATCH_VMID" --purge --force >/dev/null 2>&1 || true' EXIT
pct start "$SCRATCH_VMID"
sleep 5

echo "== customizing"
pct exec "$SCRATCH_VMID" -- bash -euo pipefail -c '
  export DEBIAN_FRONTEND=noninteractive
  # a transient mirror hiccup must not kill the build — install falls back to baked indexes
  apt-get -qq update || apt-get -qq update || true
  apt-get -qq install -y openssh-server curl ca-certificates >/dev/null
  # root logs in with keys only (keys are injected per-container at pct create)
  install -d /etc/ssh/sshd_config.d
  printf "PermitRootLogin prohibit-password\nPasswordAuthentication no\n" > /etc/ssh/sshd_config.d/60-warpyard.conf
  systemctl enable ssh 2>/dev/null || systemctl enable sshd
  # instant root shell on the container console (browser console is ownership-gated;
  # same model as the VM images 9012/9013)
  for unit in container-getty@ console-getty; do
    install -d "/etc/systemd/system/${unit}.service.d"
  done
  printf "[Service]\nExecStart=\nExecStart=-/sbin/agetty --autologin root --noclear --keep-baud pts/%%I 115200,38400,9600 \$TERM\n" \
    > /etc/systemd/system/container-getty@.service.d/override.conf
  printf "[Service]\nExecStart=\nExecStart=-/sbin/agetty --autologin root --noclear --keep-baud console 115200,38400,9600 \$TERM\n" \
    > /etc/systemd/system/console-getty.service.d/override.conf
  # per-container identity is minted at create time, not baked
  apt-get -qq clean
  rm -f /etc/ssh/ssh_host_*
  truncate -s 0 /etc/machine-id
  rm -f /var/lib/dbus/machine-id
'

echo "== packaging"
pct stop "$SCRATCH_VMID"
MNT=$(pct mount "$SCRATCH_VMID" | grep -oP "'\K[^']+")
# device nodes (e.g. postfix's chroot dev/random) can't be mknod'ed inside the user
# namespace an unprivileged create extracts in — tar would fail the whole create.
# Services that need them recreate them at start.
find "$MNT" \( -type c -o -type b \) -delete
tar --numeric-owner -cpf - -C "$MNT" . | zstd -T0 -o "$CACHE/$OUT.tar.zst" -f
pct unmount "$SCRATCH_VMID"
echo "== done: local:vztmpl/$OUT.tar.zst ($(du -h "$CACHE/$OUT.tar.zst" | cut -f1))"
