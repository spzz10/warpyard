#!/bin/bash
# Nightly logical backup of the Warpyard control-plane Postgres (docs/BACKUPS.md).
# The DB is the only source of truth for ownership, IPAM, edge routes/ports and the job
# queue. This dump lands INSIDE the CP VM so the PBS vzdump of the VM carries it along —
# a restore from PBS then has a clean, consistent pg_dump next to the live cluster files.
#
# Runs as user `warpyard` from warpyard-dbbackup.timer (daily 03:30 UTC). Idempotent:
# re-running on the same day overwrites that day's dump atomically.
# Exit non-zero + a journal line on ANY failure (set -e + ERR trap) so `systemctl
# --failed` / journalctl show it — a silent backup is worse than none.
set -euo pipefail

ENV_FILE="${WARPYARD_ENV_FILE:-/opt/warpyard/.env.local}"
DEST="${WARPYARD_BACKUP_DIR:-/var/backups/warpyard}"
KEEP_DAYS="${WARPYARD_BACKUP_KEEP_DAYS:-14}"
TAG="warpyard-dbbackup"

die() {
  echo "$TAG: ERROR: $*" >&2
  logger -t "$TAG" -p user.err "ERROR: $*" || true
  exit 1
}
trap 'die "failed at line $LINENO (exit $?)"' ERR

[ -s "$ENV_FILE" ] || die "$ENV_FILE missing or empty"
# Same sourcing as the CI deploy / provision-cp.sh: the file is KEY=VALUE lines.
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
[ -n "${DATABASE_URL:-}" ] || die "DATABASE_URL not set in $ENV_FILE"
# SQLAlchemy URLs may carry a driver suffix (postgresql+psycopg://); libpq wants plain postgresql://
PG_URL="$(printf '%s' "$DATABASE_URL" | sed -E 's#^postgres(ql)?\+[A-Za-z0-9_]+://#postgresql://#')"
case "$PG_URL" in
  postgres://*|postgresql://*) ;;
  *) die "DATABASE_URL is not a postgres URL" ;;
esac

command -v pg_dump >/dev/null || die "pg_dump not installed (apt-get install postgresql-client)"
mkdir -p "$DEST" || die "cannot create $DEST"
[ -w "$DEST" ] || die "$DEST not writable by $(id -un)"

DAY="$(date -u +%F)"
OUT="$DEST/warpyard-$DAY.dump"
TMP="$OUT.tmp.$$"

umask 077
pg_dump --format=custom --no-owner --no-privileges --dbname="$PG_URL" --file="$TMP"
# a dump that pg_restore cannot even list is not a backup
pg_restore --list "$TMP" >/dev/null
chmod 600 "$TMP"
mv -f "$TMP" "$OUT"

# prune: keep KEEP_DAYS days of dumps (mtime-based, only our own files)
find "$DEST" -maxdepth 1 -type f -name 'warpyard-*.dump' -mtime +"$KEEP_DAYS" -print -delete | sed "s/^/$TAG: pruned /"

SIZE="$(du -h "$OUT" | cut -f1)"
echo "$TAG: OK $OUT ($SIZE), keeping $KEEP_DAYS days"
logger -t "$TAG" "OK $OUT ($SIZE)" || true
