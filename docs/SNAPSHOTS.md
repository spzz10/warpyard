# Snapshots

Snapshots are instant, on-host ZFS point-in-time copies of a guest's disk (qemu and lxc
alike). They live on the same storage as the guest, so they are a fast "undo", not a
backup — for off-host copies see the backups add-on (PBS).

## User snapshots

`POST /servers/{id}/snapshots {name}` / MCP `create_snapshot`. Names are sanitized to
`snap<name>`. Listed by `GET /servers/{id}/snapshots`, rolled back with
`POST .../snapshots/{name}/actions/rollback` (a job: stop → rollback → boot), deleted with
`DELETE .../snapshots/{name}`.

## Automatic safety snapshots

Before a disruptive platform action the worker takes a disk-only snapshot (no vmstate/RAM)
named `wy-auto-<action>-<YYYYmmdd-HHMM>`, description "Warpyard automatic snapshot before
<action>". They show up in every listing with `auto: true` (the dashboard labels them
"automatic") and behave like any other snapshot: roll back to one, delete one.

| Action | Snapshot taken? | Name |
|---|---|---|
| Resize (`instance.resize`) | yes, after the stop, before any config change | `wy-auto-resize-…` |
| Restore from backup (`instance.restore_backup`) | yes, after the stop, before the restore | `wy-auto-restore-…` |
| Scheduled nightly restart | yes, while running (crash-consistent disk), before the reboot | `wy-auto-restart-…` |
| User-clicked reboot / stop / start | no | — |
| Rollback to a snapshot | **no** (see below) | — |
| Rebuild | **no** (see below) | — |
| Destroy | no — the guest and all its snapshots are deleted | — |

**Best-effort.** A failed automatic snapshot never blocks the action: the worker records an
`instance.auto_snapshot` event with status `failed` and detail `auto_snapshot failed: …`,
then carries on. Creation rides the same lock/retry helpers as user snapshots, so it waits
out a concurrent vzdump or snapshot-delete instead of colliding with it.

**Retention.** After each automatic snapshot only the newest `AUTO_SNAPSHOT_KEEP` (default 3)
`wy-auto-*` snapshots per guest are kept; older automatic ones are deleted. User snapshots
(`snap…`) are never pruned by the platform.

**Opt-out per server.** `PUT /servers/{id}/auto-snapshots {"enabled": false}`, MCP
`set_auto_snapshots`, or the toggle on the dashboard's Snapshots tab. `auto_snapshots` is
reported in the server object. Turning it off leaves existing automatic snapshots in place.

## Rollback and ZFS: the "newest snapshot" rule

ZFS can only roll a dataset back to its **most recent** snapshot, and Proxmox enforces this
(`can't rollback, '<snap>' is not most recent snapshot`). Two consequences:

1. **A rollback cannot be undone.** A pre-rollback safety snapshot would itself be the
   newest snapshot and would block the very rollback it was meant to protect — so the
   platform does not take one. Rollback remains destructive; the API/MCP docs say so.
2. **Newer snapshots block a rollback.** When you roll back to snapshot S:
   - automatic snapshots newer than S are deleted by the worker first (they capture exactly
     the state you are discarding);
   - your own newer snapshots are not touched — the request is refused up front with
     `409 Delete the newer snapshot(s) first: …` so the job never fails mid-flight. Delete
     them and retry.

If you want a restore point you *can* return to after a rollback, take a manual snapshot
before the rollback **and roll back to that one later** — anything newer will have been
removed by then.

## Rebuild

Rebuild deletes the guest (`qm destroy` / `pct destroy`) and re-clones it from the template
on the same vmid. Snapshots belong to the guest's disks and die with them, so a pre-rebuild
safety snapshot would be gone the moment it mattered. Rebuild therefore takes no automatic
snapshot and stays irreversible. Take an off-host backup (backups add-on, `backup_now`) if
you need a way back from a rebuild.
