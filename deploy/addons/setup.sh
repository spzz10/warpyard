#!/usr/bin/env bash
# Warpyard add-on installer. Run it ON your server (you already have SSH):
#   curl -fsSL https://app.example.com/setup.sh | sudo bash -s docker
#   curl -fsSL https://app.example.com/setup.sh | sudo bash -s pushdeploy
#   curl -fsSL https://app.example.com/setup.sh | sudo bash -s docker pushdeploy
#   curl -fsSL https://app.example.com/setup.sh | sudo bash -s domains
#   curl -fsSL https://app.example.com/setup.sh | sudo WY_STATS_TOKEN=… bash -s stats   (command on the Metrics tab)
# Idempotent — safe to re-run (e.g. after a rebuild). Completion markers in /var/lib/warpyard.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo."; exit 1; }
MARK=/var/lib/warpyard; mkdir -p "$MARK"
WARPYARD_URL="${WARPYARD_URL:-https://app.example.com}"

apt_lock() {
  local n=0
  while fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 || fuser /var/lib/apt/lists/lock >/dev/null 2>&1; do
    [ $((n++)) -gt 60 ] && { echo "apt is busy — try again in a minute."; exit 1; }
    echo "waiting for the package manager…"; sleep 3
  done
}
apt_get() { apt_lock; DEBIAN_FRONTEND=noninteractive apt-get "$@"; }

docker_addon() {
  [ -f "$MARK/docker.done" ] && { echo "✓ Docker is already set up."; return; }
  echo "→ Installing Docker + Compose…"
  apt_get update -qq
  apt_get install -y -qq docker.io docker-compose-v2
  systemctl enable --now docker
  touch "$MARK/docker.done"
  echo "✓ Docker + Compose ready. Try:  docker run -d -p 80:80 nginx   (served at your server's URL)"
}

pushdeploy_addon() {
  # v2 = branch previews, v3 = docker-compose deploys. An older install falls through and
  # gets upgraded in place (hook + Caddyfile come from the updater below).
  local ver
  ver=$(cat /etc/warpyard-deploy-version 2>/dev/null || echo 0)
  if [ -f "$MARK/pushdeploy.done" ] && [ "$ver" -ge 3 ] 2>/dev/null; then
    echo "✓ Push-to-deploy (v$ver) is already set up."
    return
  fi
  echo "→ Installing push-to-deploy (Caddy + Node + git hook)…"
  apt_get update -qq
  apt_get install -y -qq git curl ca-certificates
  command -v node >/dev/null 2>&1 || { curl -fsSL https://deb.nodesource.com/setup_20.x | bash - >/dev/null 2>&1 || true; apt_get install -y -qq nodejs; }
  [ -x /usr/bin/caddy ] || { curl -fsSL "https://caddyserver.com/api/download?os=linux&arch=amd64" -o /usr/bin/caddy; chmod +x /usr/bin/caddy; }

  [ -d /srv/site.git ] || git init --bare -q /srv/site.git
  # the deploy hook + Caddy site config come from the control plane (same files new
  # golden images bake in — single source of truth), installed by the updater below

  mkdir -p /etc/caddy /etc/caddy/site.d /var/www/releases/initial
  [ -f /var/www/releases/initial/index.html ] || cat > /var/www/releases/initial/index.html <<'IDX'
<!doctype html><meta charset="utf-8"><title>Ready to deploy — Warpyard</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0a0c10;color:#e7eaf0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,system-ui,sans-serif}h1{font-weight:600}p{color:#97a1b2}</style>
<div style="text-align:center;max-width:460px;padding:2rem"><h1>Ready to deploy</h1><p>Push a git repo to this server (see the <b>Deploy</b> card on your Warpyard dashboard) and your site appears here.</p></div>
IDX
  [ -e /var/www/site ] || ln -sfnT /var/www/releases/initial /var/www/site
  # bootstrap config so caddy can start; the updater replaces it with the real one
  [ -f /etc/caddy/Caddyfile ] || printf ':80 {\n\troot * /var/www/site\n\tfile_server\n}\n' > /etc/caddy/Caddyfile
  cat > /etc/systemd/system/caddy.service <<'SVC'
[Unit]
Description=Caddy (Warpyard web app)
After=network.target
[Service]
ExecStart=/usr/bin/caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
ExecReload=/usr/bin/caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
Restart=always
LimitNOFILE=1048576
[Install]
WantedBy=multi-user.target
SVC
  systemctl daemon-reload
  systemctl enable --now caddy
  echo "→ Installing the deploy hook + site config (v3: branch previews + compose deploys)…"
  curl -fsSL "$WARPYARD_URL/updates/update-deploy.sh" | bash
  touch "$MARK/pushdeploy.done"
  echo "✓ Push-to-deploy ready. Back on your computer: run the two git commands on your server's Add-ons tab (git remote add warpyard …, then git push warpyard main)."
  echo "  Branch previews: flip the toggle on the Add-ons tab to route <branch>--… URLs here."
  echo "  Compose deploys: a compose.yaml in the repo (publishing a port, e.g. 8080:80) is run with docker compose — needs the docker add-on."
}

domains_addon() {
  # Custom domains on a server that holds its own HTTPS certificate: the tenant-TLS script
  # asks the control plane which domains point at this server and adds them to the Caddy
  # site, so each one gets its own certificate. Re-checked every two minutes; the last
  # answer is kept on disk, so a control-plane blip never drops a domain.
  if [ ! -f /etc/systemd/system/wy-caddy.service ]; then
    echo "✓ Nothing to do: this server's HTTPS is handled by Warpyard's edge, so custom domains already work."
    return
  fi
  if [ -f /etc/caddy/custom-domains.caddy ]; then
    echo "✗ /etc/caddy/custom-domains.caddy already defines domains by hand. Remove it (and its import in"
    echo "  /etc/caddy/Caddyfile) first, or the same domain would be defined twice and Caddy would not start."
    return
  fi
  echo "→ Installing custom-domain sync…"
  # keep a hand-set upstream from an older script (e.g. reverse_proxy 127.0.0.1:8080)
  if [ ! -f /etc/warpyard-upstream ] && [ -f /usr/local/bin/wy-caddy-conf.sh ]; then
    up=$(sed -n 's/.*reverse_proxy \([A-Za-z0-9.:-]*\).*/\1/p' /usr/local/bin/wy-caddy-conf.sh | head -n1)
    [ -n "$up" ] && [ "$up" != "localhost:80" ] && [ "$up" != '$up' ] && echo "$up" > /etc/warpyard-upstream
  fi
  cat > /usr/local/bin/wy-caddy-conf.sh <<'CONF'
#!/bin/bash
# (re)generate this server's Caddy site: its own name plus its custom domains (wy-domains v1).
# `wy-caddy-conf.sh reload` also reloads a running Caddy when the list changed.
label="$(hostname -s)"
base="${WY_BASE_DOMAIN:-example.com}"
cp_url="${WARPYARD_URL:-https://app.example.com}"
up="$(cat /etc/warpyard-upstream 2>/dev/null)"; up="${up:-localhost:80}"
state=/var/lib/warpyard; cache="$state/domains"; mkdir -p "$state"
if list="$(curl -fsS --max-time 10 "$cp_url/site-hosts/$label" 2>/dev/null)"; then
  printf '%s\n' "$list" \
    | grep -E '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$' \
    | grep -v -F ".$base" | head -n 20 > "$cache.new" || true
  mv "$cache.new" "$cache"
fi
hosts="$label.$base"
if [ -f "$cache" ]; then while read -r d; do [ -n "$d" ] && hosts="$hosts, $d"; done < "$cache"; fi
new="$(printf '%s {\n\treverse_proxy %s\n}' "$hosts" "$up")"
old="$(cat /run/wy-site.caddy 2>/dev/null)"
if [ "$new" != "$old" ]; then
  printf '%s\n' "$new" > /run/wy-site.caddy
  if [ "${1:-}" = reload ] && systemctl is-active -q wy-caddy; then
    # a list Caddy refuses must never take the working site down: put the last one back
    if ! /usr/local/bin/caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
      [ -n "$old" ] && printf '%s\n' "$old" > /run/wy-site.caddy
      echo "wy-caddy-conf: Caddy refused the new domain list, kept the previous one" >&2
    fi
  fi
fi
exit 0
CONF
  chmod 755 /usr/local/bin/wy-caddy-conf.sh
  cat > /etc/systemd/system/wy-caddy-domains.service <<'SVC'
[Unit]
Description=Warpyard custom-domain sync
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/bin/wy-caddy-conf.sh reload
SVC
  cat > /etc/systemd/system/wy-caddy-domains.timer <<'TMR'
[Unit]
Description=Warpyard custom-domain sync (every 2 minutes)
[Timer]
OnBootSec=45
OnUnitActiveSec=120
[Install]
WantedBy=timers.target
TMR
  systemctl daemon-reload
  systemctl enable --now wy-caddy-domains.timer >/dev/null 2>&1
  /usr/local/bin/wy-caddy-conf.sh reload
  touch "$MARK/domains.done"
  echo "✓ Custom domains sync every two minutes. Serving now: $(head -n1 /run/wy-site.caddy | sed 's/ {$//')"
}

stats_addon() {
  # Memory and disk figures for the Metrics tab, plus the "disk almost full" email. A small
  # script reads /proc and df once a minute and posts the numbers to the control plane. It
  # only sends; nothing connects into this server. Remove with: … | sudo bash -s stats-remove
  local tok="${WY_STATS_TOKEN:-}"
  if [ -z "$tok" ] && [ -s /etc/warpyard-stats.token ]; then tok="$(cat /etc/warpyard-stats.token)"; fi
  case "$tok" in
    wyg_*) ;;
    *) echo "✗ Copy the full command from this server's Metrics tab: it carries the server's own key."; return ;;
  esac
  command -v curl >/dev/null 2>&1 || { apt_get update -qq; apt_get install -y -qq curl; }
  echo "→ Installing the stats reporter…"
  ( umask 077; printf '%s\n' "$tok" > /etc/warpyard-stats.token )
  printf '%s\n' "$WARPYARD_URL" > /etc/warpyard-stats.url
  cat > /usr/local/bin/wy-stats.sh <<'STATS'
#!/bin/bash
# Warpyard stats reporter (wy-stats v1): memory and disk usage, once a minute.
tok="$(cat /etc/warpyard-stats.token 2>/dev/null)"; [ -n "$tok" ] || exit 0
url="$(cat /etc/warpyard-stats.url 2>/dev/null)"; url="${url:-https://app.example.com}"
mem() { awk -v k="$1:" '$1==k {printf "%.0f", $2*1024; f=1} END {if(!f) printf "0"}' /proc/meminfo; }
disks="$(df -P -B1 -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs -x vfat -x iso9660 2>/dev/null \
  | awk 'NR>1 && $2>0 && $6 ~ /^\/[A-Za-z0-9._\/@+:-]*$/ && !seen[$1]++ && n<8 {
      printf "%s{\"mount\":\"%s\",\"used\":%s,\"avail\":%s}", (n++?",":""), $6, $3, $4 }')"
read -r load _ < /proc/loadavg
read -r up _ < /proc/uptime
json="$(printf '{"v":1,"host":"%s","mem_total":%s,"mem_avail":%s,"swap_total":%s,"swap_free":%s,"load1":%s,"cpus":%s,"uptime":%s,"disks":[%s]}' \
  "$(hostname -s)" "$(mem MemTotal)" "$(mem MemAvailable)" "$(mem SwapTotal)" "$(mem SwapFree)" \
  "${load:-0}" "$(nproc 2>/dev/null || echo 1)" "${up%%.*}" "$disks")"
if [ "${1:-}" = show ]; then printf '%s\n' "$json"; exit 0; fi
code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 -X POST \
  -H "Authorization: Bearer $tok" -H 'Content-Type: application/json' \
  --data "$json" "$url/api/v1/agent/report" 2>/dev/null)"
case "$code" in
  200) exit 0 ;;
  403) echo "wy-stats: this key belongs to a different server; run the command from this server's Metrics tab" >&2 ;;
  *) echo "wy-stats: report not accepted (HTTP ${code:-none})" >&2 ;;
esac
[ "${1:-}" = check ] && exit 1
exit 0
STATS
  chmod 755 /usr/local/bin/wy-stats.sh
  cat > /etc/systemd/system/wy-stats.service <<'SVC'
[Unit]
Description=Warpyard stats report
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/bin/wy-stats.sh
SVC
  cat > /etc/systemd/system/wy-stats.timer <<'TMR'
[Unit]
Description=Warpyard stats report (every minute)
[Timer]
OnBootSec=30
OnUnitActiveSec=60
AccuracySec=5
[Install]
WantedBy=timers.target
TMR
  systemctl daemon-reload
  systemctl enable --now wy-stats.timer >/dev/null 2>&1
  if /usr/local/bin/wy-stats.sh check; then
    touch "$MARK/stats.done"
    echo "✓ Reporting memory and disk usage every minute. Open the server's Metrics tab to see it."
  else
    echo "✗ Installed, but the first report was not accepted (see the line above). It keeps trying every minute."
  fi
}

stats_remove() {
  systemctl disable --now wy-stats.timer >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/wy-stats.timer /etc/systemd/system/wy-stats.service /usr/local/bin/wy-stats.sh \
    /etc/warpyard-stats.token /etc/warpyard-stats.url "$MARK/stats.done"
  systemctl daemon-reload
  echo "✓ Stats reporter removed. The Metrics tab keeps the history it already has for a week."
}

[ $# -gt 0 ] || { echo "Usage: … | sudo bash -s [docker] [pushdeploy] [domains] [stats]"; exit 1; }
for a in "$@"; do
  case "$a" in
    docker) docker_addon ;;
    pushdeploy|push-to-deploy) pushdeploy_addon ;;
    domains) domains_addon ;;
    stats) stats_addon ;;
    stats-remove) stats_remove ;;
    *) echo "unknown add-on: $a (choices: docker, pushdeploy, domains, stats)" ;;
  esac
done
echo "All done."
