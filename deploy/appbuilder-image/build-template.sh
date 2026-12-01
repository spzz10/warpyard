#!/usr/bin/env bash
# Build the AI app-builder golden template (vmid 9030, tpl-appbuilder-2404) on the tenant
# host. MANUAL / host-side — run on pve as root, NOT from CI. Bakes the Claude Code
# CLI + Node + nginx (proxying :80 → :8080 with a "being built" fallback page) + the
# /srv/app build contract into a copy of the wy-ubuntu-2404 base image. External
# automation provisions from this image and runs headless `claude -p` sessions on the
# box to build whole apps. Refuses if 9030 already exists.
#
# Usage (from a dir containing app-CLAUDE.md, building.html, nginx-*.conf):
#   ./build-template.sh
set -euo pipefail

# Bump VMID for every rebake while clones of the old template are still alive
# (a template with linked clones can't be destroyed) — and keep register.sh in sync.
VMID=9031
NAME=tpl-appbuilder-2404-v2
ISO=/var/lib/vz/template/iso
BASE="$ISO/wy-ubuntu-2404.img"      # console autologin + quiet cloud-init already baked
IMG="$ISO/wy-appbuilder-2404.img"
STORAGE=vmpool
HERE="$(cd "$(dirname "$0")" && pwd)"

qm status "$VMID" >/dev/null 2>&1 && { echo "vmid $VMID already exists — aborting"; exit 1; }

echo "→ copy base image and grow it 3G (node + claude CLI don't fit the base's free space)"
cp -f "$BASE" "$IMG"
qemu-img resize -f qcow2 "$IMG" +3G   # the .img is actually qcow2 (matches the base)
# In-place growpart (same thing cloud-init does at first boot) — NOT virt-resize, which
# rewrites the disk and breaks GRUB. cloud-init still grows to the plan size on first boot.
virt-customize -a "$IMG" \
  --run-command 'growpart /dev/sda 1 && resize2fs /dev/sda1'

echo "→ virt-customize: node + nginx + claude CLI + build contract"
# Node from NodeSource (same reasoning as web-2404: the Debian npm package pulls 240+
# debs). Claude Code is the native self-contained binary from the official installer —
# baked at build time; DISABLE_AUTOUPDATER on the box keeps session startup fast and
# versions deterministic (rebuild the template to bump it).
virt-customize -a "$IMG" \
  --run-command 'apt-get update' \
  --install git,curl,ca-certificates,nginx,sqlite3,python3-venv,python3-pip \
  --run-command 'curl -fsSL https://deb.nodesource.com/setup_20.x | bash -' \
  --install nodejs \
  --run-command 'export HOME=/root && curl -fsSL https://claude.ai/install.sh | bash' \
  --run-command 'ln -sf /root/.local/bin/claude /usr/local/bin/claude' \
  --write '/etc/profile.d/wy-claude.sh:export DISABLE_AUTOUPDATER=1' \
  --mkdir /srv/app --mkdir /var/www \
  --copy-in "$HERE/app-CLAUDE.md:/srv/app/" \
  --run-command 'mv /srv/app/app-CLAUDE.md /srv/app/CLAUDE.md' \
  --copy-in "$HERE/building.html:/var/www/" \
  --copy-in "$HERE/nginx-wy-app.conf:/etc/nginx/sites-available/" \
  --copy-in "$HERE/nginx-upgrade-map.conf:/etc/nginx/conf.d/" \
  --run-command 'chmod 644 /var/www/building.html /srv/app/CLAUDE.md' \
  --run-command 'mv /etc/nginx/sites-available/nginx-wy-app.conf /etc/nginx/sites-available/wy-app && ln -sf /etc/nginx/sites-available/wy-app /etc/nginx/sites-enabled/wy-app && rm -f /etc/nginx/sites-enabled/default' \
  --run-command 'systemctl enable nginx' \
  --run-command 'apt-get clean && rm -rf /var/lib/apt/lists/*'

echo "→ create VM $VMID and import disk (mirrors tpl 9002)"
qm create "$VMID" --name "$NAME" --memory 2048 --cores 2 --cpu host \
  --net0 "virtio,bridge=vmbr3,tag=66,firewall=1" --scsihw virtio-scsi-single \
  --serial0 socket --vga serial0 --agent enabled=1 --ostype l26
qm importdisk "$VMID" "$IMG" "$STORAGE"
qm set "$VMID" --scsi0 "$STORAGE:vm-$VMID-disk-0,cache=writeback,discard=on,ssd=0" \
  --ide2 "$STORAGE:cloudinit" --boot order=scsi0
qm resize "$VMID" scsi0 10G
qm template "$VMID"

echo "→ per-template clone ACLs (user + config token)"
pveum acl modify "/vms/$VMID" --users warpyard@pve --roles WYConfig
pveum acl modify "/vms/$VMID" --tokens "warpyard@pve!config" --roles WYConfig

echo "→ storage ACL (idempotent, mirrors web-2404 build)"
pveum acl modify "/storage/$STORAGE" --users warpyard@pve --roles WYConfig
pveum acl modify "/storage/$STORAGE" --tokens "warpyard@pve!config" --roles WYConfig

echo "✓ template $VMID ($NAME) built. Register with: ./register.sh | sudo -u warpyard psql warpyard (on the CP)"
