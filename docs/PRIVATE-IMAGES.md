# Private images ("save server as image")

A member can turn one of their VMs into a **private image** and create more servers from it.
Under the hood it is exactly what a platform golden template is — a PVE template on the tenant
node that creates are linked-cloned from — except it is owned by a user, invisible to everyone
else, and built from a *running* server instead of a stock cloud image.

## How it works

```
POST /api/v1/servers/{id}/save-image {name}      (web: Server → Snapshots → Save as image;
                                                  MCP: save_server_image)
  → images row: slug u<uid>-<name>, category custom, status building, min_disk_gb = source plan disk
  → job image.save, holding the SOURCE's one-active-job slot (no rebuild/destroy/resize mid-copy)
       1. vmid from the tenant range (_pick_vmid — same pool of numbers as servers)
       2. temporary snapshot `wysave<image id>` on the source (guest-agent fs-freeze when the
          agent is up; crash-consistent otherwise — same as a backup)
       3. POST …/qemu/<src>/clone  full=1  snapname=wysave…  storage=TENANT_STORAGE  pool=tenants
          name=tpl-u<uid>-<name>   ← reads the snapshot, so the source keeps running
       4. strip per-instance cloud-init keys from the copy (ipconfig0, sshkeys, cicustom,
          cipassword, searchdomain) — provisioning re-injects them per new server
       5. POST …/qemu/<new>/template   (disk becomes base-<vmid>-disk-0)
       6. drop the temporary snapshot; image → active
```

Creating from it is the normal `instance.create` path: linked clone of `template_vmid`
(full clone onto the encrypted storage when the user asks for an encrypted disk), cloud-init
for hostname/keys/IP, the disk grown to the plan size. Because the copy *is* the source disk,
`min_disk_gb` is the source's plan disk and `create_server` rejects smaller plans (this check
is new and applies to every image; platform images bake 10 G so it never bites them).

**Failure = the image, never the source.** The handler catches everything, destroys whatever
half-VM exists, drops the temp snapshot and marks the row `error` with the reason. It
deliberately never raises: a dead job would flip the *source server* to `error`, which is
wrong for a side-effect-free copy. There is no automatic retry — the user deletes the failed
image and saves again.

## Limits and rules

- `MAX_PRIVATE_IMAGES` (default 3) per account, counting building/active/error rows. Each is a
  full disk copy on `TENANT_STORAGE`, so this is effectively extra disk quota.
- Source must be a **VM** (`virt=qemu`) in `running` or `stopped`. Containers are refused with
  a clear message: `pct clone` exists, but CTs here provision from tarballs with keys injected
  at `pct create`, and there is no key-injection path for a cloned CT — a CT flavour needs its
  own provisioning branch (`service.VIRT_CAPS["save_image"]` is where it would be unlocked).
- Name: DNS label, ≤ 32 chars → slug `u<user id>-<name>` (globally unique; the user sees the
  name, the API/MCP use the slug).
- Visibility: the owner only — create picker ("Your images" group), `GET /api/v1/images`
  (`private: true`, `owner: "you"`, `status`), MCP `list_images`. `create_server` re-checks
  ownership server-side and answers "Unknown plan or image" for anyone else's slug.
- Delete (`DELETE /api/v1/images/{slug}`, MCP `delete_image`, Account → Images): refused while
  a non-destroyed server references it (its disk is a linked clone of the template) or while
  it is still building. Otherwise the template VM is destroyed on the node; the row is
  hard-deleted when no server ever referenced it, else kept as `retired` (slug renamed to
  `<slug>-retired-<id>` so the name is free again) for FK integrity of destroyed servers.
  If PVE refuses the destroy (e.g. a linked clone the DB doesn't know about), the API answers
  502 and the row is untouched.

## Why the template lives in the `tenants` pool (host-side ACLs)

Platform templates are outside the pool and each gets an explicit `/vms/<vmid>` ACL
(`docs/PVE-SETUP.md`). The config token cannot grant ACLs (no `Permissions.Modify` — and it
must never have it), so a per-VM grant for every saved image would need a root step.

PVE's clone permission check is `VM.Clone on /vms/{src}` **and** (`VM.Allocate on /vms/{newid}`
**or** `VM.Allocate on /pool/{pool}` when `pool=` is passed); pool ACLs are inherited by every
guest in the pool (`PVE/API2/Qemu.pm`: "pool permissions are automatically inherited if VM
already exists inside a pool"). So a clone made with `pool=tenants`:

- is allowed by the existing `/pool/tenants` WYConfig + WYPool grants (that is how servers are
  created today),
- can be templated (`VM.Allocate` on the new vmid — inherited from the pool),
- can later be cloned from (`VM.Clone` on it — inherited from the pool),
- can be destroyed by the same token.

**No new host-side ACL is required** for the live ACL set (`pvesh get /access/acl` on pve,
2026-09-02: `/pool/tenants` → WYConfig+WYPool for `warpyard@pve!config`; `/storage/vmpool-enc`
and `/storage/vmpool` → WYConfig; `/sdn/zones/localnetwork` → WYConfig). Snapshot create/delete
on the source is `VM.Snapshot` (in WYConfig). The reconciler knows these templates are ours
(`Image.owner_id` set) and does not flag them as orphans.

What was *not* live-tested (no deploy from this branch): that PVE really lets the config token
POST `/template` on a pool member and clone from the resulting template. Both follow from the
documented permission checks; verify with the first real save, and if a 403 appears the
fallback is the platform-template recipe (`pveum acl modify /vms/<vmid> --tokens
"warpyard@pve!config" --roles WYConfig`, plus the user grant) run by root.

## What a saved image carries (caveats users should know)

- **The whole disk.** Files, installed packages, every Linux user, `/root/.ssh/authorized_keys`
  (the source owner's keys), application secrets, logs, shell history. Only the owner can
  create from it, but treat it like a backup of that server.
- **cloud-init re-runs its per-instance modules on the new server.** PVE derives the NoCloud
  `instance-id` as `sha1(user_data . network_data)` (verified on pve,
  `/usr/share/perl5/PVE/QemuServer/Cloudinit.pm` `nocloud_gen_metadata`). user_data carries the
  hostname and SSH keys, network_data the static IP/MAC — all different per server, so cloud-init
  sees a new instance and applies hostname, the new server's keys and the IP. Modules that run
  `once` (per-instance) also fire again, including `ssh`.
- **SSH host keys are regenerated** by that `ssh` module: cloud-init's `ssh_deletekeys` default
  is true, and the platform's only cloud.cfg override is the quiet-output snippet
  (`deploy/os-image/build-os-template.sh` → `99-warpyard-quiet.cfg`), so the default stands.
  Not verified by booting a clone from this branch — check `ssh-keygen -lf
  /etc/ssh/ssh_host_ed25519_key.pub` differs between source and clone on the first real use.
  (Users' `known_hosts` will differ per server; expected.)
- **`/etc/machine-id` is duplicated.** cloud-init does not reset it. Harmless here (static IPs
  from IPAM, no DHCP client-id use), but anything keyed on machine-id (systemd-journald,
  some licensing) sees two identical machines.
- **Source config keys are stripped** from the template (ipconfig0/sshkeys/cicustom/
  cipassword/searchdomain). Everything else in the VM config (cores/memory/cpu/net0 model,
  serial console, agent) is inherited and then overwritten by the plan at create.
- The **MAC is new** (PVE assigns one on clone) and the firewall ipsets are rewritten by
  `apply_ipfilter` to the new server's IP, so the copy cannot spoof the source.
- Snapshots of the source are **not** part of the image (the clone reads one snapshot, the
  temporary one, which is deleted afterwards).
- The template sits on `TENANT_STORAGE` (the encrypted pool in production); linked clones
  from it live there too, so unencrypted creates from a private image are still at rest on the
  encrypted dataset. Fine, just different from platform templates on `vmpool`.
