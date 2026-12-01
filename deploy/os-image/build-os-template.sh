#!/usr/bin/env bash
# Build a Warpyard OS golden template (cloud-init VM) from a stock upstream cloud image.
# MANUAL / host-side — run as root on the tenant hypervisor (pve), NOT from CI.
#
#   ./build-os-template.sh <vmid> <name> <cloud-image URL or local path> [--uefi]
#   e.g. ./build-os-template.sh 9042 tpl-debian-13 https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2
#
# Any distro whose upstream cloud image ships cloud-init works: the control plane only
# needs (1) cloud-init to apply hostname/keys/static IP, (2) sshd on :22 for the readiness
# probe, (3) an images row pointing at the template (deploy/os-image/catalog.sh).
#
# Bakes (mirrors the hand-built wy-ubuntu-2404 base, tpl 9012 — see docs/PVE-SETUP.md):
#   - serial console autologin as root (browser console is ownership-gated already)
#   - quiet cloud-init (output to /var/log/cloud-init-output.log, not the console)
#   - sshd: root key-only (PermitRootLogin prohibit-password, no passwords)
# No package installs, so the libguestfs appliance needs no network and the bake is fast.
# Image UPDATES get a NEW vmid (linked clones pin the old template — never delete it),
# then flip the row: UPDATE images SET template_vmid=<new> WHERE slug='<slug>';
set -euo pipefail

VMID="${1:?usage: build-os-template.sh <vmid> <name> <url|file> [--uefi]}"
NAME="${2:?usage: build-os-template.sh <vmid> <name> <url|file> [--uefi]}"
SRC="${3:?usage: build-os-template.sh <vmid> <name> <url|file> [--uefi]}"
UEFI=0; [ "${4:-}" = "--uefi" ] && UEFI=1
ISO=/var/lib/vz/template/iso
STORAGE="${STORAGE:-vmpool}"   # ZFS — tenant clones become ZFS linked clones (same as 9012/9013)
BRIDGE="${BRIDGE:-vmbr3}"
DISK_GB="${DISK_GB:-10}"       # baked size → images.min_disk_gb
export LIBGUESTFS_BACKEND=direct
HERE="$(cd "$(dirname "$0")" && pwd)"

qm status "$VMID" >/dev/null 2>&1 && { echo "vmid $VMID already exists — aborting"; exit 1; }

# 1. fetch the stock image (kept as src-<file> so rebuilds don't re-download)
if [[ "$SRC" =~ ^https?:// ]]; then
  STOCK="$ISO/src-$(basename "$SRC")"
  [ -s "$STOCK" ] || { echo "→ download $SRC"; curl -fL --retry 3 -o "$STOCK.part" "$SRC" && mv "$STOCK.part" "$STOCK"; }
else
  STOCK="$SRC"; [ -s "$STOCK" ] || { echo "no such file $STOCK"; exit 1; }
fi
IMG="$ISO/wy-$NAME.qcow2"
echo "→ convert $STOCK → $IMG"
qemu-img convert -O qcow2 "$STOCK" "$IMG"

# 2. detect init system: OpenRC (Alpine) has no systemd drop-ins
OSID=$(virt-cat -a "$IMG" /etc/os-release | sed -n 's/^ID=//p' | tr -d '"')
echo "→ distro: $OSID"
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
cat > "$W/99-warpyard-quiet.cfg" <<'CFG'
# Warpyard: send cloud-init output to the log, not the serial console (no boot spam)
output: {all: ">> /var/log/cloud-init-output.log"}
CFG
cat > "$W/60-warpyard.conf" <<'CFG'
PermitRootLogin prohibit-password
PasswordAuthentication no
CFG
cat > "$W/autologin.conf" <<'CFG'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --keep-baud --noclear %I $TERM
CFG

RELABEL=(); virt-customize --help 2>&1 | grep -q -- --selinux-relabel && RELABEL=(--selinux-relabel)
ARGS=(
  --mkdir /etc/cloud/cloud.cfg.d --copy-in "$W/99-warpyard-quiet.cfg:/etc/cloud/cloud.cfg.d/"
  --mkdir /etc/ssh/sshd_config.d --copy-in "$W/60-warpyard.conf:/etc/ssh/sshd_config.d/"
  # make sure sshd actually reads sshd_config.d (all current distros do; belt and braces).
  # openSUSE 16 keeps the vendor sshd_config in /usr/etc (which already Includes it).
  --run-command '[ ! -f /etc/ssh/sshd_config ] || grep -q "sshd_config.d" /etc/ssh/sshd_config || sed -i "1i Include /etc/ssh/sshd_config.d/*.conf" /etc/ssh/sshd_config'
)
if [ "$OSID" = alpine ]; then
  # OpenRC/busybox init: autologin = login -f root on the serial line (no agetty flags)
  ARGS+=(--run-command 'sed -i -E "s#^ttyS0::.*#ttyS0::respawn:/bin/login -f root#" /etc/inittab; grep -q "^ttyS0::" /etc/inittab || echo "ttyS0::respawn:/bin/login -f root" >> /etc/inittab')
  # ifupdown-ng hook: writes resolv.conf (no resolvconf on the image → DNS dead) and sends a
  # gratuitous ARP (no GARP → a recycled IP stays unreachable while the gateway holds the old
  # VM's MAC; the readiness probe then times out). Systemd distros do both natively.
  ARGS+=(--mkdir /etc/network/if-up.d --copy-in "$HERE/alpine-if-up.d-warpyard-net:/etc/network/if-up.d/"
         --run-command 'mv /etc/network/if-up.d/alpine-if-up.d-warpyard-net /etc/network/if-up.d/warpyard-net && chmod 755 /etc/network/if-up.d/warpyard-net')
else
  ARGS+=(--mkdir /etc/systemd/system/serial-getty@ttyS0.service.d
         --copy-in "$W/autologin.conf:/etc/systemd/system/serial-getty@ttyS0.service.d/")
fi
echo "→ virt-customize bake"
virt-customize -a "$IMG" "${RELABEL[@]}" "${ARGS[@]}"

# 3. VM shell (mirrors tpl 9012), import, template
echo "→ create VM $VMID ($NAME) + import disk"
qm create "$VMID" --name "$NAME" --memory 1024 --cores 1 --cpu host \
  --net0 "virtio,bridge=$BRIDGE,tag=66,firewall=1" --scsihw virtio-scsi-single \
  --serial0 socket --vga serial0 --agent enabled=1 --ostype l26
if [ "$UEFI" = 1 ]; then
  qm set "$VMID" --bios ovmf --efidisk0 "$STORAGE:0,efitype=4m,pre-enrolled-keys=0"
fi
qm importdisk "$VMID" "$IMG" "$STORAGE"
qm set "$VMID" --scsi0 "$STORAGE:vm-$VMID-disk-$([ "$UEFI" = 1 ] && echo 1 || echo 0),cache=writeback,discard=on,ssd=0" \
  --ide2 "$STORAGE:cloudinit" --boot order=scsi0
qm resize "$VMID" scsi0 "${DISK_GB}G"
qm template "$VMID"

echo "→ per-template clone ACLs (user + config token — both are required)"
pveum acl modify "/vms/$VMID" --users warpyard@pve --roles WYConfig
pveum acl modify "/vms/$VMID" --tokens "warpyard@pve!config" --roles WYConfig

echo "✓ template $VMID ($NAME) built from $(basename "$STOCK"); min_disk_gb=$DISK_GB"
