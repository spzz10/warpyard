#!/usr/bin/env bash
# Build every OS template in images.txt that doesn't exist yet (host-side, as root on pve).
#   ./build-all.sh            # all missing
#   ./build-all.sh debian-13  # just these slugs
# Logs to /var/log/warpyard-os-image.log; a failing image doesn't stop the others.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ONLY=("$@"); LOG=/var/log/warpyard-os-image.log
ok=(); bad=()
while IFS='|' read -r slug vmid name distro version blurb uefi url; do
  [[ -z "$slug" || "$slug" == \#* ]] && continue
  if [ ${#ONLY[@]} -gt 0 ]; then printf '%s\n' "${ONLY[@]}" | grep -qx "$slug" || continue; fi
  if qm status "$vmid" >/dev/null 2>&1; then echo "= $slug: vmid $vmid exists, skipping"; continue; fi
  echo "== $slug → tpl-$slug ($vmid) $(date -Is)" | tee -a "$LOG"
  flag=""; [ "$uefi" = uefi ] && flag=--uefi
  if "$HERE/build-os-template.sh" "$vmid" "tpl-$slug" "$url" $flag >>"$LOG" 2>&1; then
    ok+=("$slug"); echo "   ✓ $slug"
  else
    bad+=("$slug"); echo "   ✗ $slug (see $LOG)"
    # leave nothing half-made: a failed build must not squat the vmid
    qm status "$vmid" >/dev/null 2>&1 && qm destroy "$vmid" --purge >/dev/null 2>&1
  fi
done < "$HERE/images.txt"
echo "built: ${ok[*]:-none}   failed: ${bad[*]:-none}"
