#!/usr/bin/env bash
# Legacy entry point (deploy-image v2 updater). The versioned updater is now
# update-deploy.sh (v3 = previews + compose deploys); this just runs it so the old
# `curl …/updates/update-previews.sh | sudo bash` line in docs/emails keeps working.
set -euo pipefail
BASE_URL="${WARPYARD_UPDATES_URL:-https://app.example.com/updates}"
exec bash -c "$(curl -fsSL "$BASE_URL/update-deploy.sh")"
