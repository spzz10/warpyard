# Control-plane backups and job workers

The control-plane Postgres (`warpyard` DB on the CP VM) is the **only** source of truth
for ownership, IPAM, edge routes/ports, saved images and the job queue. Proxmox knows
which guests exist, not who owns them or which public port maps where. Lose the DB and
every tenant VM becomes an orphan. This page covers what protects it and how to get
it back.

## What is backed up, where

| Layer | What | Where | Schedule / retention |
|---|---|---|---|
| Logical dump | `pg_dump --format=custom` of `$DATABASE_URL` | `/var/backups/warpyard/warpyard-YYYY-MM-DD.dump` on the CP VM (owner `warpyard`, mode 600) | `warpyard-dbbackup.timer` daily 03:30 UTC, keeps 14 days |
| VM image | whole CP VM (disk incl. the live cluster files *and* the dumps above) | PBS vzdump job | nightly, `keep-last=2` |

The two compose: the PBS backup makes the dumps off-host; the dumps make the PBS
restore trustworthy (a vzdump of a running Postgres is crash-consistent at best — a
`pg_dump` is transactionally consistent, and 14 days of them lets you go back past a
bad migration or a fat-fingered admin action, which `keep-last=2` alone cannot).

Pieces (all in the repo, installed by `deploy/provision-cp.sh` and re-installed on
every CI deploy):

- `deploy/warpyard-dbbackup.sh` — the dump script. Sources `/opt/warpyard/.env.local`
  the same way the deploy does, strips any SQLAlchemy driver suffix from `DATABASE_URL`,
  writes to a temp file, verifies it with `pg_restore --list`, `mv`s it into place,
  prunes dumps older than 14 days. Any failure exits non-zero with a `warpyard-dbbackup:
  ERROR` line in the journal, so `systemctl --failed` shows a red unit the next morning.
- `deploy/warpyard-dbbackup.service` / `.timer` — oneshot as user `warpyard`,
  `OnCalendar=*-*-* 03:30:00 UTC`, `Persistent=true` (a missed run fires after boot).

Make sure the PBS vzdump job for the CP VM runs **after** ~03:35 UTC so the night's
dump is inside the night's VM backup.

Check it is working:

```bash
systemctl list-timers warpyard-dbbackup.timer          # next/last run
journalctl -u warpyard-dbbackup --since -2d            # "OK /var/backups/warpyard/... (size)"
sudo ls -l /var/backups/warpyard/                      # ~14 files, 600 warpyard:warpyard
sudo systemctl start warpyard-dbbackup.service         # take one now (safe, idempotent)
```

## Restoring the control plane from a dump

Scenario: the CP VM is back (fresh provision, or restored from PBS) but the database
is gone, corrupt, or you need to roll it back to a known-good night.

1. **Stop everything that writes.** The workers and API must not touch the DB while it
   is being replaced; the reconciler would otherwise "repair" Proxmox against a half-loaded
   table.
   ```bash
   sudo systemctl stop warpyard-api warpyard-workers.target warpyard-reconciler.timer warpyard-reconciler.service
   sudo systemctl stop warpyard-dbbackup.timer   # don't let tonight's run overwrite evidence
   ```
2. **Pick the dump.** Local: `ls -l /var/backups/warpyard/`. From PBS (VM restored
   elsewhere, or the disk is gone): mount the backup with `proxmox-backup-client
   map`/`mount` or restore the VM to a scratch VMID and copy
   `/var/backups/warpyard/warpyard-<date>.dump` off it. Verify it reads:
   `pg_restore --list warpyard-<date>.dump | head`.
3. **Keep the current state, even if broken.** `sudo -u postgres pg_dump -Fc warpyard >
   /root/warpyard-pre-restore-$(date +%F-%H%M).dump || true` — a bad restore should
   never be the *second* loss of the day.
4. **Recreate the database empty and load the dump.** `--clean --if-exists` is not enough
   for a DB that lost tables; drop and recreate is deterministic.
   ```bash
   sudo -u postgres psql -qc "DROP DATABASE IF EXISTS warpyard;"
   sudo -u postgres psql -qc "CREATE DATABASE warpyard OWNER warpyard;"
   sudo -u postgres pg_restore --dbname=warpyard --no-owner --role=warpyard -j 2 \
        /var/backups/warpyard/warpyard-<date>.dump
   sudo -u postgres psql -qc "ALTER DATABASE warpyard OWNER TO warpyard;"
   ```
   The dump is made with `--no-owner --no-privileges` so it loads regardless of which
   role runs the restore; `--role=warpyard` makes the objects land owned by the app user.
5. **Bring the schema to the running code.** The dump carries `alembic_version`; a newer
   deploy may have migrations on top: run them the way CI does.
   ```bash
   cd /opt/warpyard && set -a && . ./.env.local && set +a
   sudo -u warpyard env DATABASE_URL="$DATABASE_URL" ./.venv/bin/alembic upgrade head
   ```
6. **Sanity-check before starting workers.** Count the things that matter and compare
   with what Proxmox shows — the reconciler will flag drift, but it should not be a
   surprise.
   ```bash
   sudo -u postgres psql warpyard -c "select status, count(*) from instances group by 1;"
   sudo -u postgres psql warpyard -c "select status, count(*) from jobs group by 1;"
   ```
   Jobs in `running` are stale by definition (their worker is gone): they are reclaimed
   automatically after `STALE_LOCK_SECONDS` (or immediately by the worker instance that
   owned them — the `locked_by` id is stable per instance). Anything that was mid-flight
   when the dump was taken re-runs; handlers are idempotent.
7. **Start the API, then the workers, then the reconciler.**
   ```bash
   sudo systemctl start warpyard-api
   sudo systemctl start warpyard-worker@1 warpyard-worker@2 warpyard-workers.target
   sudo systemctl start warpyard-reconciler.timer warpyard-dbbackup.timer
   journalctl -u warpyard-reconciler -f   # first pass: expect drift findings, not errors
   ```
   Then log in, open a server page, and check its ports/routes match the edge
   (`https://app.example.com` → server → Networking). Restoring an older dump can
   resurrect a destroyed VM's record (reconciler: "missing on Proxmox") or forget a
   VM created after the dump (reconciler: "unknown guest in pool") — resolve those by
   hand from the reconciler output, never by re-running the create.

## Restore drill (quarterly, ~15 min, on a scratch DB — not prod)

1. `sudo -u postgres createdb wy_drill && sudo -u postgres pg_restore -d wy_drill --no-owner /var/backups/warpyard/$(ls -t /var/backups/warpyard | head -1)` — last night's dump loads without errors.
2. `sudo -u postgres psql wy_drill -c "select count(*) from instances; select version_num from alembic_version;"` — counts match prod, revision matches `alembic heads` in `/opt/warpyard`.
3. `journalctl -u warpyard-dbbackup --since -15d | grep -c OK` — 14 or 15; `ls /var/backups/warpyard | wc -l` — 14.
4. On PBS: the CP VM's newest backup is from last night and its `/var/backups/warpyard/` contains today's dump (file restore browser or `proxmox-backup-client mount`).
5. `sudo -u postgres dropdb wy_drill`; note the date + outcome in Trilium under Runbooks.

## Workers (why there are two, and why that is safe)

Job handlers run as `warpyard-worker@1` and `warpyard-worker@2` (systemd template
`deploy/warpyard-worker@.service`; `WORKER_ID=%i`). Long handlers — backups, restores,
image saves — legitimately run for up to an hour, while `queue.STALE_LOCK_SECONDS` is
300. That combination is only safe because a running job is *heartbeated*:

- `queue.claim()` = `SELECT … FOR UPDATE SKIP LOCKED` on Postgres **plus** a
  compare-and-set `UPDATE … WHERE status IN (queued, failed)`, so two workers can never
  win the same row on any dialect.
- while a handler runs, a side thread in the worker bumps `jobs.locked_at` every
  `HEARTBEAT_SECONDS` (60) on its own session.
- `queue.requeue_stale()` reclaims only `running` jobs whose `locked_at` is older than
  `STALE_LOCK_SECONDS` — i.e. no heartbeat for 5 minutes = dead worker. Types listed in
  `queue.STALE_LOCK_OVERRIDES` get a longer grace (their handler timeout + 300 s) as
  defense in depth against a re-run colliding with a Proxmox/PBS task still in flight.
- on start, an instance reclaims **only** jobs whose `locked_by` is its own stable id
  (`<host>:<N>`) — a redeploy restart never steals the other instance's live job.
- instance 1 is the *sweep leader*: it alone schedules nightly backups/restarts, rechecks
  pending domains and runs the auto-sleep sweep (`WORKER_SWEEPS` forces it either way).

Ops: `systemctl restart warpyard-workers.target` restarts every instance; add capacity
with `systemctl enable --now warpyard-worker@3` (and add it to the CI restart list). The
one-mutating-job-per-instance rule (`JobConflict`) is enforced at enqueue time in the DB,
so it holds across any number of workers.
