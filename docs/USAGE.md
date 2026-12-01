# Usage accounting: transfer caps + sustained-CPU detection

Both live in `app/usage.py` and run inside the reconciler pass (`app/reconciler.py`,
systemd timer every 2 minutes) off **one** `cluster_vms()` call for the whole fleet. The pass is
fully guarded: a Proxmox error (or anything else) skips it with a log line; the drift repair
that runs before it is never affected. Samples older than 62 days are pruned every pass.

## Transfer (in + out) against the plan allowance

- Every non-terminal instance's cumulative `netin`/`netout` counters are read each pass and
  turned into a delta. First reading = nothing counted yet. A reading **below** the last one
  means the guest rebooted and the counter restarted at 0, so the new value is the delta.
- Deltas are added to `instance_usage` (one row per instance: last raw counters, current
  `month` "YYYY-MM" in UTC, `month_in_bytes`, `month_out_bytes`) and recorded as one
  `usage_samples` row per pass (delta bytes + `cpu`). A new month zeroes the totals.
- "Transfer" for the cap is **in + out**; the UI says so. GB here is 1024^3, matching the charts.
- Surfaced in `service.server_json` (`transfer: {month, used_gb, in_gb, out_gb, allowance_gb,
  pct, throttled}`), so REST and MCP carry it; on the server page (page head line + Metrics tab);
  on `/people/{id}` per server and as a "Transfer" column on `/people`.
- `Plan.transfer_gb = 0` means unmetered (no percentage, no alerts, no throttle).

### Alerts

At **>= 80%** and **>= 100%** of `Plan.transfer_gb` the owner gets one email per threshold per
month (`mailer.send_usage_alert`, branded, plain wording) and every admin gets a copy
(subject prefixed `[Warpyard]`). Markers `alerted_80_month` / `alerted_100_month` hold the month
they fired in, so nothing repeats within a month and a new month re-arms them. Crossing both in
one pass sends only the 100% notice. Each notice also lands as an `Event` (`usage.transfer-80`,
`usage.transfer-100`). Emails go out after the commit: a mail failure can lose a notice, never
duplicate one.

Subjects: `Your server '<label>' has used 80% of its monthly transfer`,
`Your server '<label>' has reached its monthly transfer allowance`.

### Cap action (`TRANSFER_CAP_ACTION`)

- `alert` (default): email only.
- `throttle`: at 100% an `instance.nic_rate` job drops the NIC to `TRANSFER_THROTTLE_MBPS`
  (default 5) through the same helper the plan rate uses (`set_nic` / `ct_net0`), and
  `throttled_month` is set. The first pass in a new month enqueues the plan rate back and
  clears the marker. One mutating job per instance applies: a conflict just retries next pass.
  A create/rebuild/resize re-applies the plan rate and clears the marker; the next pass
  re-throttles only if the server is still over the (new) allowance.

## Sustained high CPU (alert only)

`cluster_vms` gives `cpu` as a 0..1 fraction of the guest's allocated cores, so the rule is the
same for every plan size. For each **running** instance, one grouped query averages the
samples from the last `CPU_ALERT_HOURS` (default 6). If the average is >= `CPU_ALERT_PCT`
(default 90) **and** at least 80% of the expected samples are present
(`CPU_ALERT_HOURS * 3600 / RECONCILER_INTERVAL_SECONDS`), the owner and admins get one email
(subject `Sustained high CPU on '<label>'`, links to the handbook expectations), `Instance.cpu_alerted_at`
is stamped and an `Event` `usage.cpu` is written. Nothing repeats for `CPU_ALERT_COOLDOWN_HOURS`
(default 24). No automatic action is taken.

## Config knobs (`app/config.py`)

| Setting | Default | Meaning |
|---|---|---|
| `RECONCILER_INTERVAL_SECONDS` | 120 | timer cadence; sizes the expected CPU sample count |
| `TRANSFER_CAP_ACTION` | `alert` | `alert` or `throttle` at 100% |
| `TRANSFER_THROTTLE_MBPS` | 5 | NIC rate while throttled |
| `CPU_ALERT_HOURS` | 6 | averaging window |
| `CPU_ALERT_PCT` | 90 | average utilisation threshold |
| `CPU_ALERT_COOLDOWN_HOURS` | 24 | silence after a CPU notice |

Schema: migration `bb2c3d4e5f6a` (`usage_samples.cpu`, `instance_usage`, `instances.cpu_alerted_at`).
