#!/usr/bin/env bash
# Install/refresh the OS-image tooling on the tenant hypervisor from a checkout.
#   ./install-host.sh            # from a dev box: rsync to $HOST (root@192.0.2.9) and install there
#   ./install-host.sh --local    # on the PVE host itself (this checkout is the source)
# Idempotent: syncs deploy/os-image → /root/wy-os-image, installs warpyard-os-refresh.{service,timer},
# creates /var/lib/warpyard, mints the smoke + control-plane keys if missing and prints the pubkey
# that install-cp.sh needs on the control plane.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOST="${HOST:-root@192.0.2.9}"; SSH_KEY="${SSH_KEY:-$HOME/.ssh/deploy_key}"
DEST=/root/wy-os-image
if [ "${1:-}" != --local ]; then
  rsync -a --delete -e "ssh -i $SSH_KEY" --exclude '*.out' "$HERE/" "$HOST:$DEST/"
  exec ssh -i "$SSH_KEY" "$HOST" "$DEST/install-host.sh --local"
fi
[ "$(id -u)" = 0 ] || { echo "run as root on the PVE host"; exit 1; }
if [ "$HERE" != "$DEST" ]; then mkdir -p "$DEST"; rsync -a --delete --exclude '*.out' "$HERE/" "$DEST/"; fi
chmod 750 "$DEST"; chmod 750 "$DEST"/*.sh
install -m 644 "$DEST/warpyard-os-refresh.service" "$DEST/warpyard-os-refresh.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now warpyard-os-refresh.timer
mkdir -p /var/lib/warpyard
[ -s /root/.ssh/wy-smoke.pub ]   || ssh-keygen -q -t ed25519 -N '' -C wy-smoke   -f /root/.ssh/wy-smoke
[ -s /root/.ssh/wy-refresh.pub ] || ssh-keygen -q -t ed25519 -N '' -C wy-refresh -f /root/.ssh/wy-refresh
echo "✓ $DEST synced; timer: $(systemctl list-timers warpyard-os-refresh.timer --no-legend | awk '{print $1, $2, $3}')"
echo "control-plane key (install-cp.sh takes it as \$1):"
cat /root/.ssh/wy-refresh.pub
