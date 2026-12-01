#!/usr/bin/env bash
# Bring an existing push-to-deploy server up to the current deploy-image version
# (v2 = branch previews, v3 = docker-compose deploys). Run ON the server as root:
#   curl -fsSL https://app.example.com/updates/update-deploy.sh | sudo bash
# Idempotent — safe to re-run. Installs the current deploy hook + Caddy config from the
# control plane (the same files new servers get baked in), then verifies BOTH halves:
# a hook without the matching Caddy config builds things that are never served, silently.
set -euo pipefail

BASE_URL="${WARPYARD_UPDATES_URL:-https://app.example.com/updates}"
HOOK=/srv/site.git/hooks/post-receive
CADDYFILE=/etc/caddy/Caddyfile
VERSION=3

[ "$(id -u)" = 0 ] || { echo "run me with sudo"; exit 1; }
[ -d /srv/site.git ] || { echo "no /srv/site.git — this isn't a push-to-deploy server"; exit 1; }

echo "→ downloading deploy hook + Caddyfile from $BASE_URL"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "$BASE_URL/post-receive" -o "$tmp/post-receive"
curl -fsSL "$BASE_URL/Caddyfile" -o "$tmp/Caddyfile"
grep -q "previews" "$tmp/post-receive" || { echo "downloaded hook has no preview support — aborting"; exit 1; }
grep -q "compose" "$tmp/post-receive" || { echo "downloaded hook has no compose support — aborting"; exit 1; }
grep -q "previews" "$tmp/Caddyfile" || { echo "downloaded Caddyfile has no preview block — aborting"; exit 1; }
grep -q "site.d" "$tmp/Caddyfile" || { echo "downloaded Caddyfile has no site.d import — aborting"; exit 1; }

echo "→ installing (originals backed up as *.pre-v$VERSION)"
[ -f "$HOOK" ] && cp -n "$HOOK" "$HOOK.pre-v$VERSION" || true
[ -f "$CADDYFILE" ] && cp -n "$CADDYFILE" "$CADDYFILE.pre-v$VERSION" || true
install -m 0755 "$tmp/post-receive" "$HOOK"
install -m 0644 "$tmp/Caddyfile" "$CADDYFILE"
mkdir -p /var/www/previews /var/cache/npm /etc/caddy/site.d

echo "→ validating + reloading caddy"
caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null
systemctl reload caddy || systemctl restart caddy

echo "$VERSION" > /etc/warpyard-deploy-version

# self-test: the preview matcher must answer 404 (matcher active, nothing deployed yet)
# AND stamp X-Wy-Preview — that header is what lets the edge authorizer issue preview
# certs. The old config would serve the main site (200, no header) for this Host.
resp=$(curl -sI -H "Host: wy-selftest--$(hostname -s).example.com" http://localhost/ || true)
code=$(printf '%s' "$resp" | awk 'NR==1{print $2}')
printf '%s' "$resp" | grep -qi '^x-wy-preview: 1' || code="no-header($code)"
if [ "$code" = "404" ]; then
  fqdn="$(hostname -f 2>/dev/null || true)"
  case "$fqdn" in *.*) ;; *) fqdn="$(hostname -s).example.com" ;; esac
  echo "✓ deploy-image v$VERSION installed — branch previews + compose deploys are live."
  echo "  Previews:  git push warpyard some-branch  →  https://some-branch--$fqdn/"
  echo "  Compose:   add compose.yaml (publish a port, e.g. 8080:80) and push main"
  if [ -f /etc/caddy/site.d/app.caddy ]; then
    echo "  (a compose deploy is currently routed: $(cat /var/www/site-port 2>/dev/null))"
  fi
else
  echo "✗ self-test expected 404 for a bogus preview host, got '$code'."
  echo "  The Caddy preview block isn't answering — check: caddy validate; systemctl status caddy"
  exit 1
fi
