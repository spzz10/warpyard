# Warpyard — architecture (council-reviewed 2026-07-11)

## Locked decisions (2026-07-11, post-council)
1. **Audience: friends/community, invite-only.** Best-effort positioning, no hard SLA.
2. **Ingress: edge VPS required** — fresh Linode Nanode (Newark) fronts ALL public tenant
   traffic, WireGuard to the tenant VLAN (pfSense wg pattern already proven with wg1-3).
   Home IP never carries tenant traffic. (Old jvs2 Linode was deleted 2026-07-09 — new box.)
3. **pve leaves the deerchase cluster** (user-led). Pool/token scoping contains the
   control plane, not a VM escape — hostile tenants get a standalone hypervisor.
4. **Control plane runs in its own VM on a node other than pve** — never on the shared
   Docker host (.210), so an RCE in an unrelated app can't steal the Proxmox tokens, and it
   can still reconcile/report when pve is down. Tokens are privilege-split
   (power / config / console) and scoped to the tenant pool.
5. **Build, not buy** — but crib Linode's public API shapes for the domain model.

## Council carry-forwards (bake into the build)
- Anti-spoof generated, not hand-configured: IPAM writes cloud-init AND Proxmox per-VM
  ipfilter/MAC rules from the same source of truth.
- Per-user quotas + rate limiting on our own API (create/destroy loop must not DoS Proxmox).
- Enumerate all verbs incl. resize/disk-grow before coding the state machine (docs/VERBS.md).
- Postgres-backed queue only (enqueue + state transition in one transaction).
- Console tickets: bound to user+vmid, one-time use, origin-checked on WS upgrade.
- PBS restore drill before backups are sold. Image lifecycle (patch cadence, deprecation).
- Residential upload bandwidth is the platform ceiling — size plans against it.

---

Original draft below, kept for context (superseded where it conflicts with the above).

# "Linode clone" — VM leasing platform on pve (draft architecture for review)

## Context / constraints
- Hypervisor: pve = HP ProLiant DL380 Gen9 (Broadwell Xeon, dual PSU, iLO4), Proxmox VE, node 2 of 5-node "deerchase" cluster at 192.0.2.9. Currently powered off. Known history: intermittent CPU hard-LOCKUP events (2026-04-24 CPU24, 2026-05-15 CPU17); zfsshare ZFS pool destroyed 2026-07-09 and its disk physically pulled — current disk inventory unknown.
- Owner buys a 10GbE switch tomorrow and powers the box on.
- This is a home lab behind a residential/pfSense network. Existing infra: pfSense (VM on pve2), AdGuard DNS .30, Docker host .210 (runs Trilium, web-lgsm, dopers sites), GitLab EE 198.51.100.12 with CI/CD + runner LXC, PBS backup server at 192.0.2.7 (reliability unverified), Grafana/Prometheus/Loki/ELK monitoring stack, Cloudflare in front of public sites, one Linode VPS (PoppaPing prod).
- Builder has shipped: PoppaPing (FastAPI + Postgres + Stripe + CI/CD blue/green, has a paying customer), web-lgsm (Flask), multiple bots. Prefers self-hosted GitLab CI/CD.
- Goal: enterprise-grade "lease VMs to users" platform — frontend + all piping. Tenants get self-service VM create/start/stop/reboot/rebuild/destroy, SSH keys, console, billing.

## Proposed architecture

### Layer 0 — Hypervisor (don't reinvent)
Use Proxmox VE API as the hypervisor control layer. VM provisioning = clone cloud-init golden templates (Ubuntu 24.04 LTS, Debian 12, Rocky 9) + set cloud-init user-data (hostname, SSH keys, IP). Scoped Proxmox API token for the control plane, restricted by pool + privileges (VM.*, no Sys.*). All tenant VMs live in a dedicated Proxmox resource pool.

### Layer 1 — Control plane (new build)
- **API service**: FastAPI + Postgres, Docker on .210, deployed via GitLab CI/CD (mirror PoppaPing's proven pipeline: blue/green, migrations, staging).
- **Domain model**: users → orgs (later) → instances; plans (cpu/ram/disk/bandwidth); images; ssh_keys; events/audit log; invoices.
- **Async provisioner**: job queue (Postgres-backed queue or Redis + arq/celery) — every lifecycle action is an idempotent state-machine job (requested → provisioning → running → ... → destroyed) with retries and a reconciler that periodically diffs desired state (DB) vs actual state (Proxmox API) and repairs/flags drift.
- **IPAM**: control plane owns IP allocation from the tenant subnet; assigns statically via cloud-init. No DHCP for tenants.
- **Console**: browser console via Proxmox vncproxy/termproxy websocket, reverse-proxied through the API with short-lived signed tickets (this is the fiddly part — auth mapping from platform user → Proxmox ticket).

### Layer 2 — Frontend
Server-rendered FastAPI + Jinja + HTMX dashboard (matches existing skillset, fast to ship) — instance list, create wizard, per-instance page (power controls, console, metrics graphs, activity feed), SSH key manager, billing page. SPA not needed v1.

### Layer 3 — Network & tenant isolation (the hard part)
- Dedicated tenant VLAN (new 10GbE switch should be managed/VLAN-capable) — tenant VMs on their own bridge/VLAN, firewalled at pfSense: deny ALL RFC1918 (no LAN access), allow internet egress, rate-limit.
- Proxmox firewall per-VM: anti-spoofing (MAC/IP filtering), inter-tenant isolation (tenants can't talk to each other by default).
- Inbound access for users: OPEN QUESTION — residential IP. Options: (a) port-forward ranges per VM, (b) IPv6-first with each VM getting a public v6 addr, (c) a cheap cloud edge VPS as anycast-ish proxy/WireGuard concentrator forwarding public IPs to tenant VMs, (d) Cloudflare Tunnel (HTTP-only, insufficient for generic VMs).
- Bandwidth caps per plan via Proxmox NIC rate limiting.

### Layer 4 — Billing & abuse
- Stripe, flat monthly prepaid per plan v1 (no hourly metering v1 — big lift). Suspend on non-payment (stop VM, keep disk N days, then purge).
- Abuse posture: outbound SMTP blocked by default, egress firewall policy, per-VM traffic accounting, ToS. Home-IP reputation risk is real if leasing to strangers.

### Layer 5 — Ops
- Backups: PBS at .7 — nightly snapshots of tenant VMs (sellable as an add-on). Verify PBS health first (was unreachable during May incident).
- Monitoring: Proxmox exporter → existing Prometheus/Grafana; per-tenant usage from the same source; alerting on host + control plane.
- Host burn-in BEFORE any tenant workloads: memtest, multi-day stress-ng given the CPU lockup history; update BIOS/iLO; fix iLO clock (6h off).

## Phasing
- **P0 (hardware day)**: power on, burn-in, 10GbE wiring, decide disk layout (need: what disks remain? recommend ZFS mirror SSD/NVMe for VM store), decide cluster membership (keep in deerchase vs standalone — leaning: keep in cluster for mgmt convenience, isolate via pool + VLAN + API token scope).
- **P1**: golden cloud-init templates + a provisioning CLI script proving the full pipe (clone → cloud-init → IP → SSH reachable) end-to-end.
- **P2**: control plane API + DB + worker + reconciler (internal use, no UI).
- **P3**: dashboard UI + auth + SSH keys + console.
- **P4**: billing + public inbound access + abuse controls + ToS → first external user.
- **P5**: hardening pass, backup SLAs, status page (PoppaPing dogfood), load/failure testing.

## Open decisions for the owner
1. Audience: friends/community vs general public (changes abuse/billing/legal posture massively).
2. Inbound connectivity model (the residential-IP problem) — options in Layer 3.
3. pve: stay in deerchase cluster or standalone?
4. Hourly metering ever, or flat plans forever?
5. Single host now — how honest to be about no-HA in the SLA/marketing; future multi-node story.
