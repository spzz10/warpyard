# Auto-sleep (scale-to-zero)

Opt-in per server: **sleep after N idle days, wake on the first web visit.** Off by default.

## What the owner sees

- Server page → Access tab → **Auto-sleep** switch + idle-days select (1–30). Also
  `PUT /api/v1/servers/{id}/autosleep {"days": N}` (0 = off) and the MCP tool `set_autosleep`.
  `get_server` / `list_servers` carry `autosleep: {enabled, days, slept_at}`.
- A sleeping server has status **`sleeping`** (its own chip, "Wake" button on the list and the
  server page, a "Sleeping since … — wakes on first visit" banner). It is *not* `stopped`: a
  server the owner powered off never wakes by itself.
- The owner gets an email when a server goes to sleep (`mailer.send_server_alert(kind="sleeping")`).

## How it decides (`app/autosleep.py`)

The worker sweeps about once an hour (`schedule_due_sleeps`, next to the nightly restart/backup
schedulers). A **running** server with `autosleep_days > 0` is idle when, over the last
`autosleep_days` days of PVE RRD data (`week` timeframe up to 7 days, `month` above):

- average `netin + netout` **< `AUTOSLEEP_NET_BPS`** (default 2 KiB/s — SSH keepalives and
  uptime checks stay well under), **and**
- max sampled CPU **< `AUTOSLEEP_CPU_PCT`** (default 10 %),
- and the window is (almost) fully covered by live samples: a server created or woken partway
  through the window has no history yet and stays up (`COVERAGE_SLACK` / `GAP_FRACTION`).

Never slept: servers younger than their own window, servers with an active job, game servers
with players online (`gamequery`). A metrics failure skips that server for this sweep.

When idle: `instance.sleep` is enqueued — the same graceful shutdown as `instance.stop`, landing
in `sleeping` with `slept_at` set, PoppaPing monitor paused, `instance.sleep` event, owner email.

## Wake on visit

- `GET /edge/routes` marks a route `"sleeping": true` while the server is `sleeping` or still
  waking (`starting`/`booting` with `slept_at` set).
- The edge agent renders such hosts with `render_wake_snippet`: instead of proxying to the VM,
  every request is rewritten to `/edge/wake` on the control plane (over WireGuard, the same
  `CP_PROXY` the gate uses) with `X-Wy-Host`. `/favicon.ico` still gets the platform monogram.
- `GET /edge/wake` is public by design (the app vhost blocks `/edge*`, so it is only reachable
  through a tenant host's snippet). It only takes a hostname, only acts when that hostname's
  server is `sleeping`, is idempotent while waking (one active job per instance), is throttled
  per client (`ratelimit` bucket `wake`, sized for a browser refreshing every 6 s), and answers
  a **503** "Waking up <host>… about a minute" page with `<meta http-equiv="refresh" content="6">`.
  Unknown host → 404; a host that is already awake → 200 page that reloads (the edge is at most
  one poll behind).
- The wake path is `instance.wake`: start + hand-off to `instance.await_ready`, so the route
  keeps showing the wake page until the OS actually answers on SSH, then flips back on the next
  agent poll (≤15 s). `await_ready` clears `slept_at` and resumes the monitor. The dashboard /
  API / MCP **start** also works from `sleeping` (immediate `running`, like any user start).

## Limitations (by design)

- **SSH forwards and game/user ports are raw TCP/UDP** — they can't show a wake page and never
  wake a server. Use the dashboard Wake button, `start` via API/MCP, or open the web address.
- **TLS-passthrough hosts** are edge-terminated while asleep (the VM's own cert can't answer
  when the VM is off). The edge issues an on-demand Let's Encrypt cert for the host on the first
  sleeping visit if it doesn't already hold one — that counts against the shared ~50/week
  budget once per host, after which it's cached. Plain `http://` visits redirect to https as usual.
- **Gated hosts** stay gated: the wake snippet keeps `forward_auth` in front, so only signed-in
  members can wake a gated server.
- **Branch previews** of a sleeping server also wake it (`<slug>--<host>` maps to `<host>`); new
  preview certs can't be issued while the VM is off (the authorizer's HEAD probe fails).
- A wake is a full boot: ~30–60 s for a VM, a few seconds for a container.
- Turning auto-sleep off on a server that is already asleep leaves it asleep (it still wakes on
  a visit or a start) — nothing powers on behind the owner's back.

## Deploying the edge half

The agent is a single file copied by hand (no CI for the edge): `edge/warpyard-edge-agent.py`
→ `/usr/local/bin/warpyard-edge-agent`, run by `warpyard-edge-agent.service`
(`edge/systemd/`). After merging:

```bash
scp -i ~/.ssh/deploy_key edge/warpyard-edge-agent.py admin@203.0.113.10:/tmp/warpyard-edge-agent
ssh -i ~/.ssh/deploy_key admin@203.0.113.10 \
  'sudo install -m 755 -o root -g root /tmp/warpyard-edge-agent /usr/local/bin/warpyard-edge-agent \
   && sudo systemctl restart warpyard-edge-agent && sleep 20 && sudo journalctl -u warpyard-edge-agent -n 5 --no-pager'
```

The old agent ignores the `sleeping` flag (a sleeping host then behaves like any powered-off
server: 502 → welcome page, or a refused passthrough connection) — so the control plane can ship
first and the edge can follow.
