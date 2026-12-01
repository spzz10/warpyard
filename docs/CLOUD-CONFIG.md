# User cloud-config at create time

Every qemu OS image is a cloud-init image, so a tenant can paste a `#cloud-config` document
when creating a server (create page → "Cloud-config", API `POST /api/v1/servers` body field
`user_data`, MCP `create_server(user_data=…)`). It runs on first boot and again on rebuild,
is stored on the instance (`instances.user_data`) and shown read-only on the server page.

```yaml
#cloud-config
package_update: true
packages: [git, htop]
timezone: UTC
write_files:
  - path: /etc/motd
    content: "hello from cloud-config\n"
runcmd:
  - curl -fsSL https://get.docker.com | sh
```

## Rules (enforced in `app/cloudconfig.py`, surfaced as a 422)

- VM images only. LXC has no cloud-init — a container create with a non-empty document is
  rejected (never silently dropped).
- Must parse (PyYAML `safe_load`, aliases refused) as a YAML **mapping**; a plain shell script
  is rejected with a hint. Empty / comment-only documents count as "none".
- ≤ 32 KiB.
- Platform-owned keys are refused, naming the offenders: `hostname`, `fqdn`,
  `manage_etc_hosts`, `ssh_authorized_keys`, `disable_root`, `users`, `user`. Everything else
  (`packages`, `package_update`, `runcmd`, `bootcmd`, `write_files`, `timezone`, …) passes through.

## How it reaches the VM

Proxmox's `cicustom user=` snippet **replaces** the auto-generated user-data entirely, so the
worker renders the whole document itself (`cloudconfig.render_user_data`):

1. the platform part — byte-for-byte what PVE generates for a tenant VM today (checked with
   `qm cloudinit dump <vmid> user`): `hostname`/`fqdn` = short label, `manage_etc_hosts: true`,
   `user: root`, `disable_root: false`, `ssh_authorized_keys` = the owner's account keys,
   `chpasswd: {expire: false}`, `package_upgrade: true`;
2. the user's mapping deep-merged on top — dicts merge, lists append, user scalars win
   (e.g. `package_upgrade: false` is honoured); platform keys always win.

The result is written to `<SNIPPET_DIR>/wy-user-<vmid>.yml` on the node and referenced as
`cicustom: user=<SNIPPET_STORAGE>:snippets/wy-user-<vmid>.yml[,vendor=…wy-tls.yml]` — the TLS
vendor snippet stays when end-to-end TLS is on. `ipconfig0`/`nameserver` are untouched: network
config still comes from PVE. Rebuild runs the same provisioning path (snippet rewritten);
destroy removes the snippet (best-effort — an orphan is inert).

## Getting the snippet onto the node

PVE's storage upload API (pve-manager 9.2) only takes `iso | vztmpl | import` — snippets can't
be uploaded through the API. The worker therefore runs
`ssh -i $SNIPPET_SSH_KEY $SNIPPET_SSH_USER@$SNIPPET_SSH_HOST wy-snippet put|rm wy-user-<vmid>.yml`
(content on stdin). `wy-snippet` (`deploy/snippets/wy-snippet`) lives on the node and is pinned
as the key's **forced command**, so that key can only write/delete `wy-user-*.yml` in the
snippet directory — nothing else, no shell.

Settings (`app/config.py`): `SNIPPET_STORAGE=local`, `SNIPPET_SSH_HOST=192.0.2.9`,
`SNIPPET_SSH_USER=root`, `SNIPPET_SSH_KEY=~/.ssh/wy-snippet` (`~` = the service user's home,
`/opt/warpyard` in prod). Host-side setup is in `docs/PVE-SETUP.md` → "User cloud-config".

No extra PVE ACL is needed: `user=local:snippets/…` goes through the same `Datastore.Audit`
check on `/storage/local` that the existing `vendor=local:snippets/wy-tls.yml` already passes
with the config token (`WYTmplRead`).
