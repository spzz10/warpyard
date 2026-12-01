#!/usr/bin/env bash
# Emit the SQL that registers the appbuilder-2404 image row — pipe into psql on the
# control plane:  ./register.sh | sudo -u warpyard psql warpyard
# Registered active: create_server refuses non-active images and external automation
# (API/MCP clients) provisions this slug directly. It's honest in the catalog (a plain
# Ubuntu + Claude box) so a dashboard user creating one just gets the placeholder page +
# preinstalled CLI. Keep the blurb/guidance product-neutral — no integration names.
set -euo pipefail
cat <<'SQL'
BEGIN;
INSERT INTO images (slug, name, distro, version, template_vmid, min_disk_gb, status, category, lgsm_game, ports, default_plan, blurb, guidance, created_at)
VALUES ('appbuilder-2404', 'AI App Builder', 'ubuntu', '24.04', 9031, 10, 'active', 'os', '', '', 'wy-2-2',
        'Ubuntu 24.04 with Claude Code, Node 20 and nginx preinstalled — a ready-to-build box for custom apps',
        'Your app is served at your server''s URL (a placeholder page shows until something listens on port 8080). Claude Code is preinstalled: SSH in and run it to build your app.',
        now())
ON CONFLICT (slug) DO UPDATE SET
  name = EXCLUDED.name, template_vmid = EXCLUDED.template_vmid, min_disk_gb = EXCLUDED.min_disk_gb,
  status = EXCLUDED.status, category = EXCLUDED.category, default_plan = EXCLUDED.default_plan,
  blurb = EXCLUDED.blurb, guidance = EXCLUDED.guidance;
COMMIT;
SQL
