# Warpyard network model

## Tenant VLAN 66 (built + verified 2026-07-11)

Tenant VMs are fully isolated from the home LAN. Path:

```
tenant VM  --(vmbr3, VLAN tag 66)-->  pve  --(trunk)-->  pve2 enp4s0
   --(vtnet1.66)-->  pfSense opt6 "WARPYARD" 10.66.0.1/24  --(NAT)-->  WAN
```

- **pve**: every tenant NIC is `virtio=<mac>,bridge=vmbr3,tag=66,firewall=1`
  (set by `ProxmoxClient.set_nic`). vmbr3 is VLAN-aware. Templates 9000/9001 keep an
  untagged NIC — the tag is applied per-instance at clone time.
- **pfSense** (2.8.1): VLAN 66 on the LAN trunk `vtnet1`, interface `opt6` =
  `10.66.0.1/24`. Gateway + subnet only; **no DHCP** (Warpyard IPAM assigns statically
  via cloud-init). `10.66.0.0/24` is in `tonatsubnets`, so hybrid outbound NAT already
  covers tenant egress.

### Firewall rules on opt6 (order matters — first match wins)

1. block → `(self)`  — tenants cannot reach the firewall (web UI, SSH, DNS).
2. block → `RFC1918_ALL` (10/8, 172.16/12, 192.168/16) — no LAN, no DMZ, no other tenant subnet, no VPN nets.
3. block → tcp `:25` — no outbound SMTP (abuse posture).
4. pass  → `opt6 net` to any — internet egress only.

Because rule 2 blocks all RFC1918 before the pass, tenants can only reach the public
internet. DNS: tenants get `1.1.1.1 8.8.8.8` via cloud-init (`TENANT_NAMESERVERS`) since
LAN DNS (AdGuard/unbound) is unreachable by design.

### Verified empirically (test VM 10.66.0.10, since destroyed)

| Check | Expected | Result |
|---|---|---|
| `https://example.com` | works | ✓ 200 (after public DNS) |
| ping 8.8.8.8 | works | ✓ |
| reach 192.0.2.210 (LAN) | blocked | ✓ |
| reach 198.51.100.12 (GitLab DMZ) | blocked | ✓ |
| reach 10.66.0.1 (pfSense) | blocked | ✓ |
| outbound tcp/25 | blocked | ✓ |

pfSense config backup before changes: `/cf/conf/config.xml.pre-warpyard-vlan-20260711`.
**No DNS/unbound changes were made** (per the LAN-DNS-loop incident 2026-07-10).

## Ingress (edge VPS) — WORKING end-to-end (2026-07-11)

`warpyard-edge` = Linode 100587160, Atlanta, **203.0.113.10**. DNS live:
`example.com`, `*.example.com`, `edge.example.com` → edge IP (unproxied, Cloudflare).
Hardened: admin+key+sudo, UFW (deny in; allow 22/80/443 tcp + 443 udp + 51824 udp WG),
key-only SSH, fail2ban (systemd backend), unattended upgrades, chrony.

### Proven path
`internet → edge :443 → Caddy → WireGuard (wg0 10.10.66.2) → pfSense (tun_wg0 10.10.66.1)
→ VLAN 66 → tenant 10.66.0.x`. Verified: `https://test.example.com` served a tenant's
page with a valid Let's Encrypt cert (22 ms hop over WG).

### WireGuard
- pfSense `tun_wg0` 10.10.66.1/30, udp 51824, **assigned as interface opt10** with a
  static ipaddr (mirroring opt7/8/9 — assigning WITHOUT a static ipaddr strips the
  WG-managed address). Pass rule on opt10: `src 10.10.66.0/30 → dst 10.66.0.0/24`
  (fields must be `address` for literal CIDRs; `network` = interface keyword only).
  WAN pass rule allows edge udp 51824. Backups: `config.xml.pre-warpyard-wg-20260711`,
  `.pre-warpyard-wgassign-20260711`.
- edge `wg0` 10.10.66.2/30, AllowedIPs 10.10.66.0/30 + 10.66.0.0/24, endpoint
  172.127.48.243:51824. `wg-quick@wg0`. Return traffic is stateful (edge-initiated).

### Caddy (edge)
- Custom build (v2.11.4) with `caddy-dns/cloudflare`, but ingress uses **on-demand TLS
  over HTTP-01** — so no CF/DNS token sits on the exposed edge. `*.example.com` site
  block; per-host routes imported from `/etc/caddy/routes.d/*.caddy`.
- **On-demand cert issuance is gated** by `warpyard-authorizer` (systemd, 127.0.0.1:9280):
  Caddy asks before issuing; the authorizer approves only hosts that have a live route
  snippet (+ apex). Stops randoms pointing DNS at the edge and exhausting ACME limits.
- **Edge agent** (`edge/warpyard-edge-agent.py`) polls control-plane `GET /edge/routes`
  over WG, renders one snippet per HTTP route, reloads Caddy on change. NOT yet installed
  as a service — waiting on the control plane's deployment location (must be reachable
  from the edge over WG; may need AllowedIPs widened to the control-plane IP).
- **Real client IPs on passthrough hosts (2026-10-04)** — SNI passthrough hands the VM a TCP
  stream from the edge (`10.10.66.2`), so the VM never sees the visitor's address.
  `instances.proxy_protocol` (operator-set, default off) makes the agent render that
  instance's layer4 routes as `proxy { proxy_protocol v2; upstream VM:443 }`. **Order matters:**
  the VM's Caddy must accept the header BEFORE the flag goes on, or its HTTPS breaks:
  `servers :443 { listener_wrappers { proxy_protocol { timeout 5s; allow 10.10.66.2/32 } tls } }`
  in its global options (connections without the header keep working). Then
  `UPDATE instances SET proxy_protocol = true WHERE id = <id>;` on the control plane; the
  agent picks it up on its next poll. Rollback = set it false. On: a game-host tenant, analytics (#174).
- Raw TCP/UDP (`edge_mappings`) = per-mapping **socat systemd units** (`warpyard-fwd-<proto>-<port>`)
  + ufw rules, reconciled by the edge agent. Public port bands: SSH `2200+id`, image game
  ports `30000+id*4+j`, **self-serve user ports `40000-49999`** (next-free; opened from the
  server page Ports card / `POST /servers/{id}/ports` / MCP `open_port`, capped per server,
  `edge_mappings.source` user vs system).
- **Choosing the public port (2026-10-04)** — `POST /servers/{id}/ports` takes an optional
  `public_port`: that exact number in the self-serve band, when it is free for that protocol;
  the other protocol may hold the same number only on the same server. For game servers that
  need public == VM port or TCP and UDP on one number (Satisfactory 7777 + 8888, 7 Days to Die
  26900-26902, Project Zomboid, Don't Starve Together — game hosts publishes them this way). Without
  `public_port` the allocator is unchanged (next number no protocol uses). Nothing changes on
  the edge: forwards are per-protocol units and ufw rules already.

## Platform LAN backends over WG (added 2026-07-21)

Non-tenant platform services on LAN hosts, reached from the edge over wg0. Each needs
THREE things (the .55 control plane established the pattern):

1. **edge**: host in `AllowedIPs` in `/etc/wireguard/wg0.conf` AND a live kernel route
   (`ip route add <ip>/32 dev wg0` — `wg set` alone does NOT add the route; wg-quick
   re-adds it on restart from the conf).
2. **pfSense**: pass rule on opt10 (tun_wg0), `src 10.10.66.2 → dst <ip>:<port>`.
   Backup before the gpu rules: `/cf/conf/config.xml.pre-gpu-20260721`.
   (gpu.example.com / 192.0.2.101 retired 2026-10-18: edge route, WG AllowedIPs, pfSense
   rules removed; backup `/cf/conf/config.xml.pre-gpu-cleanup-20261018`.)
3. **host UFW**: allow from `10.10.66.2` to the service port.

Current LAN backends:
| host | ports | service |
|------|-------|---------|
| 192.0.2.55 | 8000 | control plane API (app/mcp.example.com) |
| 198.51.100.50 | 5500 | btc.example.com — Sovereign Bitcoin stack front door (docker sovereign-door on pubapps, DMZ VLAN 100; moved from .210 2026-10-08) |
| 192.0.2.56 | 8080 | mempool.example.com — self-hosted mempool explorer (docker on btc-node) |

## Custom domains on servers that hold their own certificate

A server with end-to-end TLS (`Instance.tls_passthrough`) terminates HTTPS itself: the edge
only matches the SNI and passes the stream to `VM:443`. For a custom domain that means the
VM's own Caddy must have a site for the name, and the control plane has no access into
tenants to put it there. So the server pulls:

- `GET https://app.example.com/site-hosts/<label>` (public, plain text) lists the server's
  **active** custom domains, one per line (`service.site_hosts`).
- `/usr/local/bin/wy-caddy-conf.sh` on the VM (installed by `setup.sh domains`, which the
  `wy-tls.yml` cloud-init snippet runs at first boot) fetches that list, writes
  `/run/wy-site.caddy` as `<label>.example.com, <domain>, … { reverse_proxy <upstream> }`
  and reloads Caddy when it changed. `wy-caddy-domains.timer` repeats it every 2 minutes.
  Caddy then gets each name its own certificate (TLS-ALPN-01 through the passthrough).
- The last list is kept in `/var/lib/warpyard/domains`, so an unreachable control plane
  never drops a domain; a list Caddy refuses is rolled back.
- `/etc/warpyard-upstream` (optional, one line `host:port`) overrides `localhost:80`.

Servers created before 2026-11-19 (`DOMAIN_SYNC_SINCE`) have the older script: their Domains
tab shows the one-time command (`… setup.sh | bash -s domains`). A server whose owner already
wired domains by hand in `/etc/caddy/custom-domains.caddy` is left alone by the add-on.

The snippet lives on pve at `/var/lib/vz/snippets/wy-tls.yml` and is copied there by
hand from `deploy/snippets/wy-tls.yml`.

The DNS check behind "Waiting for DNS" asks a public resolver over DNS-over-HTTPS
(`DNS_DOH_URL`) and only falls back to the system resolver when that fails.

## SSH gateway: servers by name, and tunnels

`edge/warpyard-gateway.py` runs on the edge as `warpyard-gateway.service` (unit in
`edge/systemd/`, unprivileged dynamic user, needs `python3-asyncssh`, ufw `2222/tcp`). It asks
the control plane who a key belongs to (`POST /edge/ssh-auth`, edge token) and reads the
tunnel list from `/edge/routes`.

- **Jump** (`ssh -J ssh.example.com:2222 root@<name>`): a `direct-tcpip` channel to port 22 of
  one of the key owner's own running servers, nothing else. The gateway holds no credential
  for any tenant; the SSH session inside the channel is end to end. A firewall list on the
  server's SSH port applies to the jump too.
- **Tunnels** (`ssh -p 2222 -R 80:localhost:3000 <tunnel>@tunnel.example.com`): the member
  creates a named tunnel (table `tunnels`, loopback port in 21000-21999). The edge agent
  renders an ordinary edge-terminated route to `127.0.0.1:<port>`; the gateway listens there
  and carries each connection down the member's SSH session, or answers a 503 "tunnel
  offline" page when nobody is attached.
- Deploy by hand: `scp edge/warpyard-gateway.py` → `/usr/local/bin/warpyard-gateway` (no
  `.py`), `systemctl restart warpyard-gateway`. Host key: `/var/lib/warpyard-gateway/host_key`.

## Static sites

`app/sites.py` checks and re-packs an uploaded folder; the bundle is stored in Postgres
(`static_site_blobs`). `/edge/routes` lists `sites` (name, hostname, sha256); the agent
downloads `/edge/sites/<name>.zip` once per version into
`/var/lib/warpyard-sites/<hostname>/<sha256>/`, re-checks every member name, swaps the
`current` symlink and renders a `file_server` snippet (`site-<hostname>.caddy`).

## Cloud firewall

`edge_mappings.allow_from` (comma-separated IPv4 CIDRs, NULL = anyone) → `allow` on each `l4`
entry of `/edge/routes` → the agent's `sync_firewall` keeps ufw rules per forward
(`ufw allow from <cidr> to any port <p> proto <tcp|udp>`), adding new rules before deleting
old ones. What it applied is remembered in `/var/lib/warpyard-edge/firewall.json`; a forward
missing from that file is re-applied from scratch.

## Minecraft SRV records

`app/cfdns.py` + `service.sync_srv_records` (worker sweep). Needs `CF_DNS_TOKEN` (DNS edit on
the example.com zone only) and `CF_ZONE_ID` in the control plane's `.env.local`; without
them the feature is off. Only records with the comment `warpyard-srv` are ever touched.

## Status page

`status.example.com` is a static page on the edge (`edge/status/` → `/etc/caddy/status/`).
The edge agent's `StatusBook` writes `/var/lib/warpyard-status/status.json` every poll and
keeps 90 days of per-day tallies in `history.json` beside it. Components: hosted servers
(canary SSH ports named by the control plane, probed over the tunnel, never published),
control plane (did the poll answer), provisioning (the control plane's hypervisor probe,
`app/statuspage.py`), SSH gateway (local port). Maintenance windows come from the same
payload and are neither an outage nor counted against uptime.
