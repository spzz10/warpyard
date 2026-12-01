#!/usr/bin/env bash
# Emits SQL upserting the images rows from images.txt — pipe into psql on the control plane:
#   ./catalog.sh | sudo -u warpyard psql warpyard
# Rows land with STATUS (default 'deprecated' = hidden from the picker); flip to 'active'
# (STATUS=active ./catalog.sh) once each image has been proven with a real create.
#   ./catalog.sh debian-13 arch     # only these slugs
# A row already repointed at a refreshed generation (vmid 9100-9499, see refresh.sh) keeps that
# template_vmid — images.txt only knows the first-generation vmid.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
STATUS="${STATUS:-deprecated}"
ONLY=("$@")
sqlq() { printf %s "$1" | sed "s/'/''/g"; }
echo "BEGIN;"
while IFS='|' read -r slug vmid name distro version blurb uefi url; do
  [[ -z "$slug" || "$slug" == \#* ]] && continue
  if [ ${#ONLY[@]} -gt 0 ]; then printf '%s\n' "${ONLY[@]}" | grep -qx "$slug" || continue; fi
  cat <<SQL
INSERT INTO images (slug, name, distro, version, template_vmid, min_disk_gb, status, category, lgsm_game, ports, default_plan, blurb, guidance, created_at)
VALUES ('$(sqlq "$slug")', '$(sqlq "$name")', '$(sqlq "$distro")', '$(sqlq "$version")', $vmid, 10, '$STATUS', 'os', '', '', '', '$(sqlq "$blurb")', NULL, now())
ON CONFLICT (slug) DO UPDATE SET
  name = EXCLUDED.name, distro = EXCLUDED.distro, version = EXCLUDED.version,
  template_vmid = CASE WHEN images.template_vmid BETWEEN 9100 AND 9499 THEN images.template_vmid ELSE EXCLUDED.template_vmid END,
  min_disk_gb = EXCLUDED.min_disk_gb,
  status = EXCLUDED.status, category = 'os', blurb = EXCLUDED.blurb;
SQL
done < "$HERE/images.txt"
echo "COMMIT;"
