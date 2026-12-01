#!/usr/bin/env bash
# Emit the SQL that registers the k3s image row — pipe into psql on the control plane:
#   ./register.sh | sudo -u warpyard psql warpyard                # hidden (deprecated)
#   STATUS=active ./register.sh | sudo -u warpyard psql warpyard  # once proven E2E
# ports=tcp:6443 → the edge forwards the Kubernetes API on a per-server public port, which
# connect_info() substitutes into the guidance as {endpoint}.
set -euo pipefail
STATUS="${STATUS:-deprecated}"
VMID="${VMID:-9060}"
cat <<SQL
BEGIN;
INSERT INTO images (slug, name, distro, version, template_vmid, min_disk_gb, status, category, lgsm_game, ports, default_plan, blurb, guidance, created_at)
VALUES ('k3s', 'k3s (Kubernetes)', 'ubuntu', '24.04', $VMID, 10, '$STATUS', 'app', '', 'tcp:6443', 'wy-2-4',
        'Single-node Kubernetes with Traefik ingress',
        'First boot installs k3s — give it 3-5 minutes. kubectl works on the server right away (SSH in). To use it from your machine: scp /root/kubeconfig.yaml over your SSH address and set its server line to https://{endpoint} (that is the Kubernetes API through the edge). Any Ingress you create is served at your server''s URL by Traefik; the placeholder page is namespace wy-placeholder. Details: /root/CREDENTIALS.txt.',
        now())
ON CONFLICT (slug) DO UPDATE SET
  name = EXCLUDED.name, template_vmid = EXCLUDED.template_vmid, min_disk_gb = EXCLUDED.min_disk_gb,
  status = EXCLUDED.status, category = EXCLUDED.category, ports = EXCLUDED.ports,
  default_plan = EXCLUDED.default_plan, blurb = EXCLUDED.blurb, guidance = EXCLUDED.guidance;
COMMIT;
SQL
