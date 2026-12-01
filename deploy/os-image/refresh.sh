#!/usr/bin/env bash
# Periodic refresh of the Warpyard OS golden templates (host-side, as root on pve).
# Runs monthly from warpyard-os-refresh.timer; by hand:
#   ./refresh.sh                 # every catalog slug
#   ./refresh.sh alpine-3.24     # just these slugs
#   ./refresh.sh --dry-run [..]  # print the plan, build nothing
#
# Per slug: allocate the next never-used vmid in 9100-9499 → drop the cached upstream image →
# build-os-template.sh into the new vmid (tpl-<slug>-<YYYYmm>) → SMOKE TEST it (linked clone
# 9601 on the tenant VLAN, cloud-init must reach done/running and own 10.66.0.248) → promote
# (repoint the control-plane images row over a forced-command SSH key) → retire older
# generations (qm destroy; a template pinned by linked clones fails to destroy and is simply
# retried next month). Any failure leaves the current row untouched, destroys the half-built
# template and moves on to the next slug; exit status is non-zero if any slug failed.
#
# State: /var/lib/warpyard/os-image-gen.json  {slug: {gens: [live vmids, last = current],
#        retired: [destroyed vmids]}} — a vmid is NEVER reused, even after destroy.
# Log:   /var/log/warpyard-os-image.log (build output goes there too).
# Env:   WY_KEEP_GENS=1 (live generations to keep besides 9012/9013), WY_MIN_FREE_GB=6,
#        WY_SMOKE_MODE=auto|ssh|serial, WY_SMOKE_TIMEOUT=180.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
LOG=/var/log/warpyard-os-image.log
STATE=/var/lib/warpyard/os-image-gen.json
RANGE_LO=9100; RANGE_HI=9499
PROTECTED="9012 9013"                 # hand-built bases — never retired
ISO=/var/lib/vz/template/iso
SMOKE_VMID=9601; SMOKE_IP=10.66.0.248; SMOKE_GW=10.66.0.1
SMOKE_MAC=BC:24:11:57:60:01           # fixed MAC so the gateway's ARP entry stays valid run to run
SMOKE_KEY=/root/.ssh/wy-smoke
CP_KEY=/root/.ssh/wy-refresh; CP_USER=admin@192.0.2.55
KEEP="${WY_KEEP_GENS:-1}"
MIN_FREE_GB="${WY_MIN_FREE_GB:-6}"
SMOKE_MODE="${WY_SMOKE_MODE:-auto}"
SMOKE_TIMEOUT="${WY_SMOKE_TIMEOUT:-180}"
DRY=0; ONLY=()
for a in "$@"; do case "$a" in --dry-run|-n) DRY=1;; -h|--help) sed -n '2,20p' "$0"; exit 0;; *) ONLY+=("$a");; esac; done

log()  { printf '%s refresh: %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }
warn() { printf '%s refresh: !! %s\n' "$(date -Is)" "$*" | tee -a "$LOG" >&2; }
say()  { [ "$DRY" = 1 ] && printf '   %s\n' "$*" || log "$*"; }

# ---- state file (python3: PVE has no jq) --------------------------------------------------
state() {  # state gens <slug> | used | add <slug> <vmid> | retire <slug> <vmid>
  python3 - "$STATE" "$@" <<'PY'
import json, os, sys
path, op, args = sys.argv[1], sys.argv[2], sys.argv[3:]
try:
    st = json.load(open(path))
except Exception:
    st = {}
def ent(s): return st.setdefault(s, {"gens": [], "retired": []})
if op == "gens":
    print(" ".join(map(str, st.get(args[0], {}).get("gens", []))))
elif op == "used":
    u = set()
    for e in st.values(): u.update(e.get("gens", [])); u.update(e.get("retired", []))
    print(" ".join(map(str, sorted(u))))
elif op == "add":
    e = ent(args[0]); v = int(args[1])
    if v not in e["gens"]: e["gens"].append(v)
elif op == "retire":
    e = ent(args[0]); v = int(args[1])
    e["gens"] = [g for g in e["gens"] if g != v]
    if v not in e["retired"]: e["retired"].append(v)
if op in ("add", "retire"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    json.dump(st, open(tmp, "w"), indent=1); os.replace(tmp, path)
PY
}
PLANNED=()   # vmids handed out during this run (dry-run has no state writes)
next_vmid() {  # sets NEXT_VMID (not a subshell: PLANNED must accumulate across slugs)
  local used v
  used=" $(state used) ${PLANNED[*]:-} "
  for ((v = RANGE_LO; v <= RANGE_HI; v++)); do
    [[ "$used" == *" $v "* ]] && continue
    [ -e "/etc/pve/qemu-server/$v.conf" ] && continue
    [ -e "/etc/pve/lxc/$v.conf" ] && continue
    PLANNED+=("$v"); NEXT_VMID=$v; return 0
  done
  return 1
}

# ---- smoke test -----------------------------------------------------------------------------
smoke_cleanup() {
  qm status "$SMOKE_VMID" >/dev/null 2>&1 || return 0
  qm stop "$SMOKE_VMID" --skiplock 1 >/dev/null 2>&1 || true
  qm destroy "$SMOKE_VMID" --purge --skiplock 1 >>"$LOG" 2>&1 || warn "could not destroy smoke VM $SMOKE_VMID"
}
smoke_mode() {  # ssh if the host can reach the tenant VLAN, else serial console
  case "$SMOKE_MODE" in ssh|serial) echo "$SMOKE_MODE"; return;; esac
  if ip -br -4 a | grep -q ' 10\.66\.0\.' || ! ip route get "$SMOKE_IP" 2>/dev/null | grep -q ' via '; then echo ssh; return; fi
  ping -c1 -W2 "$SMOKE_GW" >/dev/null 2>&1 && echo ssh || echo serial
}
serial_probe() {  # one round trip on the serial socket: newline (expect a '#' prompt) then the check
  local sock="/var/run/qemu-server/$SMOKE_VMID.serial0" out
  [ -S "$sock" ] || return 1
  out=$( (printf '\n'; sleep 2; printf 'echo WY_BEGIN; cloud-init status; ip -4 addr; echo WY_END\n'; sleep 5) \
        | timeout 12 socat -T 8 - "UNIX-CONNECT:$sock" 2>/dev/null | tr -d '\r')
  grep -q '#' <<<"$out" || return 1
  local body; body=$(sed -n '/^WY_BEGIN$/,/^WY_END$/p' <<<"$out")
  grep -qx 'WY_END' <<<"$body" || return 1
  SMOKE_OUT=$(grep -E 'status:|inet ' <<<"$body" | tr -s ' ' | tr '\n' ';')
  grep -qE 'status: *(done|running)' <<<"$body" && grep -q "inet $SMOKE_IP/" <<<"$body"
}
smoke_verify_serial() {
  local t0=$SECONDS
  while (( SECONDS - t0 < SMOKE_TIMEOUT )); do serial_probe && return 0; sleep 5; done
  return 1
}
smoke_verify_ssh() {
  local t0=$SECONDS
  while (( SECONDS - t0 < SMOKE_TIMEOUT )); do nc -z -w2 "$SMOKE_IP" 22 2>/dev/null && break; sleep 3; done
  nc -z -w2 "$SMOKE_IP" 22 2>/dev/null || return 1
  local out
  out=$(ssh -i "$SMOKE_KEY" -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=no \
          -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "root@$SMOKE_IP" 'cloud-init status; ip -4 addr' 2>&1 | tr -d '\r')
  SMOKE_OUT=$(grep -E 'status:|inet ' <<<"$out" | tr -s ' ' | tr '\n' ';')
  grep -qE 'status: *(done|running)' <<<"$out" && grep -q "inet $SMOKE_IP/" <<<"$out"
}
smoke_test() {  # smoke_test <template vmid>
  local tpl="$1" mode; SMOKE_OUT=""
  [ -s "$SMOKE_KEY.pub" ] || ssh-keygen -q -t ed25519 -N '' -C wy-smoke -f "$SMOKE_KEY"
  smoke_cleanup
  qm clone "$tpl" "$SMOKE_VMID" --name wy-smoke >>"$LOG" 2>&1 || { warn "smoke: clone of $tpl failed"; return 1; }
  qm set "$SMOKE_VMID" --ipconfig0 "ip=$SMOKE_IP/24,gw=$SMOKE_GW" --ciuser root --sshkeys "$SMOKE_KEY.pub" \
     --nameserver 1.1.1.1 --net0 "virtio=$SMOKE_MAC,bridge=vmbr3,tag=66,firewall=0" >>"$LOG" 2>&1 \
     || { warn "smoke: qm set failed"; return 1; }
  qm start "$SMOKE_VMID" >>"$LOG" 2>&1 || { warn "smoke: start failed"; return 1; }
  mode=$(smoke_mode); log "smoke: $tpl → $SMOKE_VMID started, verifying via $mode (≤${SMOKE_TIMEOUT}s)"
  if [ "$mode" = ssh ]; then
    smoke_verify_ssh && { log "smoke: OK via ssh [$SMOKE_OUT]"; return 0; }
    warn "smoke: ssh path failed [$SMOKE_OUT] — falling back to serial console"
  fi
  smoke_verify_serial && { log "smoke: OK via serial [$SMOKE_OUT]"; return 0; }
  warn "smoke: FAILED [$SMOKE_OUT]"; return 1
}

# ---- promote / retire -----------------------------------------------------------------------
promote() {  # promote <slug> <vmid>  → repoint the control-plane row
  local out
  out=$(ssh -i "$CP_KEY" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new \
          "$CP_USER" "wy-repoint-image $1 $2" 2>&1)
  if [ "$out" = "$1|$2" ]; then log "promote: images.$1 → $2"; return 0; fi
  warn "promote: repoint failed for $1 → $2: $out"; return 1
}
destroy_template() {  # destroy_template <vmid> → 0 on success (also removes the intermediate qcow2)
  local v="$1" name
  [[ " $PROTECTED " == *" $v "* ]] && { warn "refusing to destroy protected template $v"; return 1; }
  (( v >= 9040 )) || { warn "refusing to destroy $v (outside the OS-template ranges)"; return 1; }
  name=$(qm config "$v" 2>/dev/null | sed -n 's/^name: //p')
  if qm destroy "$v" --purge >>"$LOG" 2>&1; then
    [ -n "$name" ] && rm -f "$ISO/wy-$name.qcow2"
    return 0
  fi
  return 1
}
retire_old() {  # retire_old <slug> — keep the newest $KEEP live gens, destroy the rest (unless pinned)
  local slug="$1" gens old n
  read -ra gens <<<"$(state gens "$slug")"
  n=${#gens[@]}
  for ((i = 0; i < n - KEEP; i++)); do
    old=${gens[$i]}
    if ! qm status "$old" >/dev/null 2>&1; then log "retire: $old already gone"; state retire "$slug" "$old"; continue; fi
    if destroy_template "$old"; then log "retire: destroyed $old (+ its wy-*.qcow2)"; state retire "$slug" "$old"
    else warn "retire: $old still pinned (linked clones?) — left in place, retried next run"; fi
  done
}

# ---- one slug -------------------------------------------------------------------------------
CUR_NEW=""    # half-built template to destroy if we die mid-slug
cleanup_exit() { smoke_cleanup; [ -n "$CUR_NEW" ] && qm status "$CUR_NEW" >/dev/null 2>&1 && qm destroy "$CUR_NEW" --purge >>"$LOG" 2>&1; }
trap cleanup_exit EXIT

refresh_one() {  # refresh_one slug vmid name distro version blurb uefi url
  local slug="$1" cat_vmid="$2" uefi="$7" url="$8" new name src flag gens cur free
  read -ra gens <<<"$(state gens "$slug")"
  # first refresh of a slug: the catalog's first-generation template (9040+) becomes a retirement
  # candidate; the hand-built 9012/9013 never do.
  if [ ${#gens[@]} -eq 0 ] && (( cat_vmid >= 9040 )) && [[ " $PROTECTED " != *" $cat_vmid "* ]]; then
    [ "$DRY" = 1 ] || state add "$slug" "$cat_vmid"; gens=("$cat_vmid")
  fi
  next_vmid || { warn "$slug: no free vmid in $RANGE_LO-$RANGE_HI"; return 1; }; new=$NEXT_VMID
  name="tpl-$slug-$(date +%Y%m)"; src="$ISO/src-$(basename "$url")"
  flag=""; [ "$uefi" = uefi ] && flag=--uefi
  cur=$cat_vmid; [ ${#gens[@]} -gt 0 ] && cur=${gens[${#gens[@]}-1]}
  if [ "$DRY" = 1 ]; then
    # after promotion the live list is gens+new; everything but the newest $KEEP gets retired
    local ndrop=$(( ${#gens[@]} + 1 - KEEP )); (( ndrop < 0 )) && ndrop=0
    echo "== $slug: live gens [${gens[*]:-none}] (current $cur) → build $new ($name) $flag"
    echo "   from $url"
    echo "   rm $src; smoke via $(smoke_mode) on $SMOKE_VMID; promote row → $new; retire: ${gens[*]:0:$ndrop}"
    return 0
  fi
  free=$(df --output=avail -BG "$ISO" | tail -1 | tr -dc 0-9)
  (( free >= MIN_FREE_GB )) || { warn "$slug: only ${free}G free under $ISO (need $MIN_FREE_GB) — skipping"; return 1; }
  log "== $slug: gen $new ($name) from $url"
  rm -f "$src" "$src.part"
  CUR_NEW="$new"
  if ! "$HERE/build-os-template.sh" "$new" "$name" "$url" $flag >>"$LOG" 2>&1; then
    warn "$slug: build of $new failed (see $LOG)"
    qm status "$new" >/dev/null 2>&1 && qm destroy "$new" --purge >>"$LOG" 2>&1
    state retire "$slug" "$new"; CUR_NEW=""; return 1
  fi
  state add "$slug" "$new"       # recorded even if it's destroyed below: the vmid is spent
  if ! smoke_test "$new"; then
    smoke_cleanup; warn "$slug: smoke test failed — destroying $new, row stays on $cur"
    destroy_template "$new"; state retire "$slug" "$new"; CUR_NEW=""; return 1
  fi
  smoke_cleanup
  if ! promote "$slug" "$new"; then
    warn "$slug: promotion failed — destroying $new, row stays on $cur"
    destroy_template "$new"; state retire "$slug" "$new"; CUR_NEW=""; return 1
  fi
  CUR_NEW=""
  retire_old "$slug"
  log "✓ $slug: $new is current"
}

# ---- main -----------------------------------------------------------------------------------
if [ "$DRY" = 0 ]; then
  exec 9>/run/lock/warpyard-os-refresh.lock
  flock -n 9 || { echo "another refresh is running"; exit 1; }
  [ "$(id -u)" = 0 ] || { echo "run as root on the PVE host"; exit 1; }
  mkdir -p "$(dirname "$STATE")"
  log "---- refresh start (slugs: ${ONLY[*]:-all}, keep=$KEEP) ----"
fi
ok=(); bad=(); rows=0
while IFS='|' read -r slug vmid name distro version blurb uefi url; do
  [[ -z "$slug" || "$slug" == \#* ]] && continue
  if [ ${#ONLY[@]} -gt 0 ]; then printf '%s\n' "${ONLY[@]}" | grep -qx "$slug" || continue; fi
  rows=$((rows + 1))
  if refresh_one "$slug" "$vmid" "$name" "$distro" "$version" "$blurb" "$uefi" "$url"; then ok+=("$slug"); else bad+=("$slug"); fi
done < "$HERE/images.txt"
[ "$rows" -gt 0 ] || { echo "no matching slugs in images.txt"; exit 1; }
if [ "$DRY" = 1 ]; then echo "dry-run: ${#ok[@]} slug(s) planned, state=$STATE"; exit 0; fi
log "---- refresh done: ok=${ok[*]:-none} failed=${bad[*]:-none} ----"
[ ${#bad[@]} -eq 0 ]
