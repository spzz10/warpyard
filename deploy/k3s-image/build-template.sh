#!/usr/bin/env bash
# Build the k3s (single-node Kubernetes) golden template. MANUAL / host-side — run as root
# on the tenant hypervisor (pve), NOT from CI. Same shape as deploy/os-image and
# deploy/web-image: copy wy-ubuntu-2404.img, virt-customize in the first-boot installer,
# qm create/importdisk/template, per-template clone ACLs.
#
#   scp -r deploy/k3s-image root@192.0.2.9:/root/wy-k3s-image
#   ssh root@192.0.2.9 '/root/wy-k3s-image/build-template.sh'        # → vmid 9060
#
# k3s itself is installed on FIRST BOOT (official get.k3s.io, stable channel) — not baked,
# so the template stays small and the TLS SANs can include the server's real name/IP.
# Image UPDATES get a NEW vmid (linked clones pin the old template — never delete it),
# then flip the row: UPDATE images SET template_vmid=<new> WHERE slug='k3s';
set -euo pipefail

VMID="${1:-9060}"
NAME="${2:-tpl-k3s}"
ISO=/var/lib/vz/template/iso
BASE="$ISO/wy-ubuntu-2404.img"      # console autologin + quiet cloud-init already baked
IMG="$ISO/wy-k3s.img"
STORAGE="${STORAGE:-vmpool}"
BRIDGE="${BRIDGE:-vmbr3}"
HERE="$(cd "$(dirname "$0")" && pwd)"
export LIBGUESTFS_BACKEND=direct

qm status "$VMID" >/dev/null 2>&1 && { echo "vmid $VMID already exists — aborting"; exit 1; }
[ -f "$BASE" ] || { echo "missing $BASE"; exit 1; }

echo "→ copy base image"
cp -f "$BASE" "$IMG"

echo "→ virt-customize: curl + first-boot installer + placeholder manifest"
virt-customize -a "$IMG" \
  --run-command 'apt-get update' \
  --install curl,ca-certificates \
  --mkdir /opt/warpyard-k3s --mkdir /var/lib/warpyard \
  --copy-in "$HERE/placeholder.yaml:/opt/warpyard-k3s/" \
  --copy-in "$HERE/warpyard-k3s-install:/usr/local/bin/" \
  --run-command 'chmod 755 /usr/local/bin/warpyard-k3s-install' \
  --copy-in "$HERE/warpyard-k3s.service:/etc/systemd/system/" \
  --run-command 'chmod 644 /etc/systemd/system/warpyard-k3s.service' \
  --run-command 'systemctl enable warpyard-k3s' \
  --run-command 'apt-get clean && rm -rf /var/lib/apt/lists/*'

echo "→ create VM $VMID ($NAME) + import disk"
qm create "$VMID" --name "$NAME" --memory 4096 --cores 2 --cpu host \
  --net0 "virtio,bridge=$BRIDGE,tag=66,firewall=1" --scsihw virtio-scsi-single \
  --serial0 socket --vga serial0 --agent enabled=1 --ostype l26
qm importdisk "$VMID" "$IMG" "$STORAGE"
qm set "$VMID" --scsi0 "$STORAGE:vm-$VMID-disk-0,cache=writeback,discard=on,ssd=0" \
  --ide2 "$STORAGE:cloudinit" --boot order=scsi0
qm resize "$VMID" scsi0 10G
qm template "$VMID"

echo "→ per-template clone ACLs (user + config token — both are required)"
pveum acl modify "/vms/$VMID" --users warpyard@pve --roles WYConfig
pveum acl modify "/vms/$VMID" --tokens "warpyard@pve!config" --roles WYConfig

echo "✓ template $VMID ($NAME) built. Register: deploy/k3s-image/register.sh | sudo -u warpyard psql warpyard"
