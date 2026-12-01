#!/usr/bin/env bash
# Control-plane side of the template refresh: installs wy-repoint-image(+wrapper) into
# /usr/local/bin and authorizes the hypervisor's wy-refresh key as a forced command for admin.
#   ./install-cp.sh "<contents of /root/.ssh/wy-refresh.pub on pve>"   # from a dev box (ssh to $CP)
#   ./install-cp.sh --local "<pubkey>"                                     # on the control plane
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
CP="${CP:-admin@192.0.2.55}"; SSH_KEY="${SSH_KEY:-$HOME/.ssh/deploy_key}"
if [ "${1:-}" != --local ]; then
  PUB="${1:?usage: install-cp.sh <wy-refresh pubkey line>}"
  ssh -i "$SSH_KEY" "$CP" "mkdir -p /tmp/wy-os-image/cp"
  scp -q -i "$SSH_KEY" "$HERE/cp/wy-repoint-image" "$HERE/cp/wy-repoint-image-wrapper" "$CP:/tmp/wy-os-image/cp/"
  scp -q -i "$SSH_KEY" "$HERE/install-cp.sh" "$CP:/tmp/wy-os-image/"
  exec ssh -i "$SSH_KEY" "$CP" "bash /tmp/wy-os-image/install-cp.sh --local '$PUB'"
fi
PUB="${2:?usage: install-cp.sh --local <wy-refresh pubkey line>}"
[[ "$PUB" =~ ^ssh-(ed25519|rsa)\ [A-Za-z0-9+/=]+ ]] || { echo "that doesn't look like a public key"; exit 1; }
sudo -n install -m 755 "$HERE/cp/wy-repoint-image" "$HERE/cp/wy-repoint-image-wrapper" /usr/local/bin/
line="command=\"/usr/local/bin/wy-repoint-image-wrapper\",restrict $PUB"
mkdir -p ~/.ssh; chmod 700 ~/.ssh; touch ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys
keypart=$(awk '{print $2}' <<<"$PUB")
if grep -qF "$keypart" ~/.ssh/authorized_keys; then
  grep -vF "$keypart" ~/.ssh/authorized_keys > ~/.ssh/authorized_keys.new; echo "$line" >> ~/.ssh/authorized_keys.new
  chmod 600 ~/.ssh/authorized_keys.new; mv ~/.ssh/authorized_keys.new ~/.ssh/authorized_keys
  echo "✓ replaced the existing wy-refresh authorized_keys entry"
else
  echo "$line" >> ~/.ssh/authorized_keys; echo "✓ added the wy-refresh forced-command key for $(whoami)"
fi
echo "✓ /usr/local/bin/wy-repoint-image{,-wrapper} installed"
