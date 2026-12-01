# Proxmox setup runbook (live host: pve = 192.0.2.9, storages vmpool + vmpool-enc)

Everything Warpyard needs on the tenant hypervisor: a resource pool, a service user
with privilege-separated API tokens, golden templates, and (optionally) an encrypted
tenant dataset, a cloud-init TLS snippet, and Proxmox Backup Server grants.

Assumptions: a **standalone** PVE host (not clustered with anything else you run — see
`docs/ARCHITECTURE.md`), a VLAN-aware bridge for tenants (`docs/NETWORK.md`), and a
ZFS storage for tenant disks (linked clones make provisioning near-instant).

## Access model

Service user `warpyard@pve` with FOUR privilege-separated tokens. **PVE gotcha #1:**
privsep tokens get the *intersection* of user ACLs and token ACLs — the user must hold
the union of all roles on each path or every token call 403s.

```
pveum pool add tenants --comment "Warpyard tenant VMs"
pveum role add WYPower   -privs "VM.PowerMgmt,VM.Audit"
pveum role add WYConfig  -privs "VM.Allocate,VM.Clone,VM.Config.CPU,VM.Config.Memory,VM.Config.Disk,VM.Config.Network,VM.Config.Cloudinit,VM.Config.Options,VM.Config.HWType,VM.Audit,VM.Snapshot,VM.Snapshot.Rollback,Datastore.AllocateSpace,Datastore.Audit,SDN.Use"
pveum role add WYConsole -privs "VM.Console,VM.Audit"
pveum role add WYBackup  -privs "VM.Backup,VM.Audit,Datastore.AllocateSpace,Datastore.Audit,SDN.Use"
                                # SDN.Use: restore re-creates net0 and 403s without it
pveum role add WYPool    -privs "Pool.Allocate,Pool.Audit"   # gotcha #2: without this,
                                # clone's pool= param is SILENTLY dropped
pveum role add WYNodeAudit -privs "Sys.Audit,Datastore.Audit"  # read-only, for the Host page

pveum user add warpyard@pve --comment "Warpyard control plane"
pveum user token add warpyard@pve power   --privsep 1
pveum user token add warpyard@pve config  --privsep 1
pveum user token add warpyard@pve console --privsep 1
pveum user token add warpyard@pve backup  --privsep 1

# user = union of roles; tokens = their single role
pveum acl modify /pool/tenants --users warpyard@pve --roles WYPower,WYConfig,WYConsole,WYBackup,WYPool
pveum acl modify /pool/tenants --tokens "warpyard@pve!power"   --roles WYPower
pveum acl modify /pool/tenants --tokens "warpyard@pve!config"  --roles WYConfig,WYPool
pveum acl modify /pool/tenants --tokens "warpyard@pve!console" --roles WYConsole
pveum acl modify /pool/tenants --tokens "warpyard@pve!backup"  --roles WYBackup

# storage grants — repeat for EVERY storage tenant disks can land on: vmpool,
# vmpool-enc (encrypted dataset) AND warpyard-pbs (gotcha #4, hit live 2026-07-13:
# a new storage entry 403s clones/backups until granted here)
pveum acl modify /storage/vmpool --users warpyard@pve --roles WYConfig,WYBackup
pveum acl modify /storage/vmpool --tokens "warpyard@pve!config" --roles WYConfig
pveum acl modify /storage/vmpool --tokens "warpyard@pve!backup" --roles WYBackup

# SDN.Use ONLY on the tenant VLAN (vmbr3 tag 66), never on the whole zone: a zone-level grant
# lets these tokens attach a guest to the LAN untagged or to any other VLAN (2026-11-13 audit).
# Clone/restore check the SOURCE guest's NIC too, so every template must carry tag=66
# (the build scripts bake it in).
pveum acl modify /sdn/zones/localnetwork/vmbr3/66 --users warpyard@pve --roles WYConfig,WYBackup
pveum acl modify /sdn/zones/localnetwork/vmbr3/66 --tokens "warpyard@pve!config" --roles WYConfig
pveum acl modify /sdn/zones/localnetwork/vmbr3/66 --tokens "warpyard@pve!backup" --roles WYBackup

# Host page (live node metrics for members) — read-only Sys.Audit
pveum acl modify /nodes/pve --users warpyard@pve --roles WYNodeAudit
pveum acl modify /nodes/pve --tokens "warpyard@pve!power" --roles WYNodeAudit
pveum acl modify /storage      --users warpyard@pve --roles WYNodeAudit
pveum acl modify /storage      --tokens "warpyard@pve!power" --roles WYNodeAudit

# per-template clone rights (repeat for each new PLATFORM template; members' private
# "saved server" templates need none of this — they are cloned INTO the pool and inherit
# its ACLs, see docs/PRIVATE-IMAGES.md)
pveum acl modify /vms/9000 --users warpyard@pve --roles WYConfig
pveum acl modify /vms/9000 --tokens "warpyard@pve!config" --roles WYConfig
```

Token secrets go in the control plane's `.env` (never in git) as
`PROXMOX_TOKEN_POWER/CONFIG/CONSOLE/BACKUP` in `user@pve!tokenid=uuid` form.

## Golden templates

Plain-distro templates are now built by `deploy/os-image/build-all.sh` (see `docs/OS-IMAGES.md`);
the recipe below is what that script automates.

Start from stock cloud images (Ubuntu `noble-server-cloudimg-amd64.img`, Debian
`debian-12-genericcloud-amd64.qcow2`). Two quality-of-life bakes are worth doing with
`virt-customize` before templating (the app's console experience expects them):

- **serial console autologin** (`serial-getty@ttyS0` `--autologin root`) — the browser
  console is already ownership-gated, so a VM password is redundant; this makes
  "open console" = instant shell.
- **quiet cloud-init**: `/etc/cloud/cloud.cfg.d/99-warpyard-quiet.cfg` with
  `output: {all: '>> /var/log/cloud-init-output.log'}` so boot output doesn't spam the
  console.

```
qm create <vmid> --name <n> --memory 1024 --cores 1 --cpu host \
  --net0 virtio,bridge=<tenant-bridge>,firewall=1 --scsihw virtio-scsi-single \
  --serial0 socket --vga serial0 --agent enabled=1 --ostype l26
qm importdisk <vmid> <image> <tenant-storage>
qm set <vmid> --scsi0 <tenant-storage>:vm-<vmid>-disk-0 --ide2 <tenant-storage>:cloudinit --boot order=scsi0
qm resize <vmid> scsi0 10G
qm template <vmid>
# + the two /vms/<vmid> ACLs above
```

Use `--cpu host` (or at least x86-64-v2): the qemu64 default breaks modern binaries
(anything built for x86-64-v2+ — mysql:8, numpy, some Go/Rust releases).

Set each image row's `min_disk_gb` to the template's **baked** disk size (10 above) —
provisioning only grows the disk when the plan is larger; equal sizes skip the resize.

## Optional: at-rest encryption dataset

```
zfs create -o encryption=aes-256-gcm -o keyformat=raw \
  -o keylocation=file:///etc/zfs/keys/<pool>.key <pool>/enc
```

Register it as a storage entry, point `TENANT_STORAGE` at it, and **grant the storage
ACLs above on it**. Keep the key file on the boot disk (NOT on the encrypted pool),
back it up offline, and enable a `zfs load-key` unit ordered before `pve-guests` so
VMs unlock on boot. Encrypted tenants require full clones (slower creates) — the
create form treats it as an opt-in per server.

## Optional: TLS-passthrough cloud-init snippet

Place the vendor snippet (self-installs Caddy on web VMs; see `docs/NETWORK.md`) on a
snippet-enabled storage, e.g. `/var/lib/vz/snippets/wy-tls.yml` on `local`, and leave
`TLS_SNIPPET=vendor=local:snippets/wy-tls.yml`.

## Optional: user cloud-config snippets (SSH writer)

Tenant-supplied cloud-config (`docs/CLOUD-CONFIG.md`) is rendered by the worker into
`/var/lib/vz/snippets/wy-user-<vmid>.yml`. The PVE upload API can't take snippets, so the
control plane writes it over SSH with a dedicated key whose forced command is the
`wy-snippet` helper (only `put|rm wy-user-*.yml` in that directory is possible).

```
# on the control plane, as root
install -d -m 700 -o warpyard -g warpyard /opt/warpyard/.ssh
sudo -u warpyard ssh-keygen -t ed25519 -N '' -C warpyard-snippets -f /opt/warpyard/.ssh/wy-snippet
cat /opt/warpyard/.ssh/wy-snippet.pub

# on pve, as root (paste the .pub line in place of <PUBKEY>)
install -m 0755 deploy/snippets/wy-snippet /usr/local/sbin/wy-snippet
echo 'command="/usr/local/sbin/wy-snippet",restrict <PUBKEY>' >> /root/.ssh/authorized_keys

# back on the control plane — first connection records the host key, then a round trip
sudo -u warpyard ssh -i /opt/warpyard/.ssh/wy-snippet -o StrictHostKeyChecking=accept-new root@192.0.2.9 wy-snippet put wy-user-0.yml <<<'#cloud-config'
sudo -u warpyard ssh -i /opt/warpyard/.ssh/wy-snippet root@192.0.2.9 wy-snippet rm wy-user-0.yml
```

Settings default to `SNIPPET_STORAGE=local`, `SNIPPET_SSH_HOST=192.0.2.9`,
`SNIPPET_SSH_USER=root`, `SNIPPET_SSH_KEY=~/.ssh/wy-snippet`. No new PVE ACL: the config
token already passes the `Datastore.Audit` check on `/storage/local` (`WYTmplRead`) that
`cicustom` volumes need — the existing TLS vendor snippet relies on the same grant.

## Optional: Proxmox Backup Server

On PBS: a dedicated datastore whose size IS the tenant backup quota, plus PBS-side
prune/GC/verify jobs. Create `warpyard@pbs` + a token with **DatastoreBackup +
DatastoreAudit on that datastore only** — PBS token permissions are ALSO the
intersection with the user's ACLs, so grant both. On PVE: register the PBS storage
(`BACKUP_STORAGE`) and give the backup role the storage grants above. The same
auth-id that creates backup groups can forget them, which is how destroyed servers'
restore points get cleaned up.

## E2E proof (run this before pointing the app at the host)

clone(pool=tenants) → **wait for the task** (gotcha #3: the clone holds the VM config
lock until the full copy finishes — config calls before that hit `got timeout`; always
poll `/nodes/.../tasks/<upid>/status`) → set cloud-init (ciuser/sshkeys/ipconfig0) →
ipfilter-net0 ipset + `ipfilter=1,macfilter=1` → start via power token → SSH as root
with the injected key at the static IP → stop → delete(purge) via config token.

Negative checks: the power token must NOT be able to delete (403 VM.Allocate), and no
token may touch VMs outside the pool.

## LXC container support (added 2026-07-16)

- Role `WYTmplRead` (= `Datastore.Audit`) ACL'd on `/storage/local` for user `warpyard@pve`
  AND token `warpyard@pve!config` — the config token must read `local:vztmpl/*` tarballs
  to `pct create` tenant containers:
  ```
  pveum role add WYTmplRead --privs "Datastore.Audit"
  pveum acl modify /storage/local --users warpyard@pve --roles WYTmplRead
  pveum acl modify /storage/local --tokens "warpyard@pve!config" --roles WYTmplRead
  ```
- Role `WYSnippetUse` (= `Datastore.AllocateSpace,Datastore.Audit`) on `/storage/local` for the
  user and the `config` token. On current PVE (creates first failed on 2026-11-13) setting
  `cicustom` checks `Datastore.AllocateSpace` on the snippet's storage (`check_volume_access`,
  vtype `snippets`); without it every VM create with the `wy-tls.yml` vendor snippet died on
  `403 Permission check failed (/storage/local, Datastore.AllocateSpace)` (found 2026-11-18).
  `local` holds only backup, vztmpl, iso and snippets, so this adds no place to put a disk.
  ```
  pveum role add WYSnippetUse -privs "Datastore.AllocateSpace,Datastore.Audit"
  pveum acl modify /storage/local --users warpyard@pve --roles WYSnippetUse
  pveum acl modify /storage/local --tokens "warpyard@pve!config" --roles WYSnippetUse
  ```
- Node-wide fork-bomb guard for containers (raw `lxc.*` keys are root-only via the API, so
  this lives on the host): `/usr/share/lxc/config/common.conf.d/02-warpyard.conf`
  ```
  # Warpyard: cap tasks per CT so a fork bomb cannot exhaust host PIDs
  lxc.cgroup2.pids.max = 4096
  ```
  Verify on a running CT from the host: `cat /sys/fs/cgroup/lxc/<vmid>/pids.max` → 4096
  (the *inner* `ns` cgroup shows "max"; enforcement is the host-side one).
- Golden CT templates: `deploy/ct-image/build-ct-template.sh` (see docs/CT-IMAGES.md).
- Operational commitment: containers share the host kernel — apply PVE kernel updates
  promptly (userns-reachable LPEs are the main residual risk).

### PBS group-forget needs Prune (fixed 2026-07-16)
Deleting a backup GROUP requires `Datastore.Modify|Datastore.Prune` — being the group's
owner with DatastoreBackup is not enough (destroy-time forgets were silently no-oping).
Granted role `DatastorePowerUser` on `/datastore/warpyard` to BOTH `warpyard@pbs` and
`warpyard@pbs!pve` (token perms = intersection). Applies to vm/ and ct/ groups alike.
