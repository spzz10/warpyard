# Push-to-deploy web image (`web-2404`)

A Netlify-ish "git push → site live" image. The build and serve happen **entirely on the
tenant VM** — there is no control-plane build and no per-deploy rollback. It's a
convenience image, not a build service. Since deploy-image **v2** it also does Netlify-style
**branch previews**, and since **v3** a repo with a compose file is run with `docker compose`
and reverse-proxied instead of served statically (see below).

## What a user does

A server created from the **web-2404** image shows a **Deploy** entry on its dashboard page
(and in the API/MCP `deploy` field):

```
git remote add warpyard ssh://root@edge.example.com:<ssh_port>/srv/site.git
git push warpyard main
```

`<ssh_port>` is the server's SSH forward port (same one shown for SSH access). Auth is the
user's SSH key (installed on the server, like normal SSH). The push runs the deploy hook and
streams its output back to the terminal.

## Hook contract (`/srv/site.git/hooks/post-receive`)

- **`main`** deploys to the live site; **any other branch** deploys a preview (v2).
- The pushed tree is checked out to a temp dir.
- If **`package.json`** exists → `npm ci && npm run build`, then the first of
  `dist/ build/ out/ public/` is published. Otherwise the checkout itself is published (static
  sites, plain HTML).
- Publish is an **atomic symlink swap** of `/var/www/site` → a new `/var/www/releases/<ts>-<sha>`
  dir. Only the last two releases are kept (disk hygiene, not a rollback feature).
- **Caddy** (baked in, `/etc/caddy/Caddyfile`) serves `/var/www/site` on `:80` with SPA
  `try_files … /index.html` fallback. The edge terminates TLS and reverse-proxies to `:80`.
- If the tree has a **compose file** → it's a *compose deploy* (v3, below), not a static one.

Image source of these files: `deploy/web-image/` (`post-receive`, `Caddyfile`, `caddy.service`,
`index.html`, `update-deploy.sh`).

## Compose deploys (deploy-image v3)

Push `main` with a `compose.yaml` / `compose.yml` / `docker-compose.yml` / `docker-compose.yaml`
at the repo root and the hook runs the stack instead of publishing files:

```
docker compose -p wy-site -f <file> --project-directory /var/www/releases/<ts>-<sha> up -d --build --remove-orphans
```

- **Needs the docker add-on** (`curl -fsSL https://app.example.com/setup.sh | sudo bash -s docker`).
  Without it the push fails with that exact line; nothing changes.
- **Published-port rule:** the site is routed to the first **published host port** in
  `docker compose config` — a service labeled `warpyard.web` wins, then a service named `web`,
  then the first service that publishes anything. Publish something other than `80`/`443`
  (Caddy owns those — a service publishing `80:80` is rejected before `up`), e.g.
  `ports: ["8080:80"]`. Caddy then reverse-proxies `:80` → `localhost:<port>` via a generated
  `/etc/caddy/site.d/app.caddy` (`caddy reload`); the port is recorded in `/var/www/site-port`.
  Preview hostnames are excluded from that route, so previews keep working.
- **Project name is stable** (`wy-site`), so each push *replaces* the previous release's
  containers (`--remove-orphans` drops services you deleted); no `down` of old releases is
  needed. `--build` means a `build:` context in the repo is rebuilt each push. Named volumes
  persist across pushes. The hook waits up to 60 s for `localhost:<port>` to answer before
  routing (it routes anyway and warns if it doesn't).
- **main-only.** A non-`main` branch with a compose file is rejected: *"compose deploys are
  main-only (previews are static)"* — previews stay static.
- **Back to static:** push `main` without a compose file → the snippet is removed and the
  static site serves again; the containers keep running until you
  `docker compose -p wy-site down`.
- **Logs / debugging** (on the server): `docker compose -p wy-site logs -f`,
  `docker compose -p wy-site ps`, `cat /var/www/site-port`, `cat /etc/caddy/site.d/app.caddy`.
  The release dir (`/var/www/site` → `/var/www/releases/<ts>-<sha>`) is the compose project
  dir, so `.env` and relative bind mounts resolve there; only the last two releases are kept.

## Branch previews (deploy-image v2)

Push any non-`main` branch → it builds the same way and serves at
`https://<slug>--<label>.example.com` (`slug` = the branch name sanitized to
`[a-z0-9-]`, never containing `--`). Delete the branch (`git push warpyard :branch`) to tear
the preview down. **Cap: 10 previews per server** — at the cap a new preview is *rejected*
with a list of current slugs (never silently evicted: an evicted URL someone shared would
just 404 with no explanation).

Previews are **per-server opt-in** (`instances.previews_enabled` — the toggle on the
Add-ons tab, `PUT /api/v1/servers/{id}/previews`, or the `set_previews` MCP tool).
Deploy-image servers default ON; add-on servers (`setup.sh pushdeploy` — the usual path,
since the image is deprecated in the picker) flip it on after installing. Gated servers
can't enable previews (a preview would bypass the gate; gating a server also switches
previews off).

How the pieces fit (pattern-based — zero per-branch state anywhere):

- **VM**: the hook publishes to `/var/www/previews/<slug>/`; the VM Caddyfile maps any
  `<slug>--…` Host to that dir. Deploys are serialized with `flock`. `npm` uses a shared
  `/var/cache/npm`.
- **Edge**: for every deploy-image host the agent renders one `wy-previews-<host>.caddy`
  pattern snippet (`/edge/routes` marks those routes `previews: true`). Preview hostnames
  are always **edge-terminated**, even when the main site is TLS-passthrough (the VM's own
  cert only covers its main hostname). Gated servers get **no** previews (a preview must
  not bypass the gate).
- **Certs**: on-demand, per preview hostname. The authorizer only approves
  `<slug>--<host>` after a HEAD probe to the VM confirms that preview exists — so nobody
  can mint certs (and burn the shared Let's Encrypt quota, ~50/week per domain) for
  made-up slugs. The 10-preview cap bounds the platform-wide issuance rate.
- **Labels**: instance names can no longer contain `--` (reserved as the preview
  separator — a name like `a--b` would collide with previews of server `b`).

**Existing servers** (image v1/v2, or an older `pushdeploy` add-on) need a one-time update —
as root on the server:

```
curl -fsSL https://app.example.com/updates/update-deploy.sh | sudo bash
```

The updater installs the current hook + Caddyfile (served straight from the control plane's
`deploy/web-image/` — the same files new images bake in), verifies both halves, and writes
`/etc/warpyard-deploy-version` (currently `3`). `update-previews.sh` (the old v2 link) just
runs it. `setup.sh pushdeploy` re-runs it whenever the recorded version is below 3. New
golden-image builds bake version `3` directly.

## Building / rebuilding the golden template (manual, host-side)

The template is **not** built from CI. On the tenant host (`pve`, as root), from a checkout
that has `deploy/web-image/`:

```bash
cd /path/to/warpyard/deploy/web-image
./build-template.sh          # bakes caddy+node+git+hook into a copy of wy-ubuntu-2404.img → tpl 9002
```

The script (see `build-template.sh`) copies `wy-ubuntu-2404.img` (which already has console
autologin + quiet cloud-init), `virt-customize`s in Caddy + Node + the bare repo & hook, then
`qm create 9002` / `importdisk` / `template`, and adds the per-template clone ACLs:

```
pveum acl modify /vms/9002 --users  warpyard@pve         --roles WYConfig
pveum acl modify /vms/9002 --tokens warpyard@pve!config  --roles WYConfig
```

(the per-template ACL gotcha from `PVE-SETUP.md` — the clone right must be granted to BOTH the
user and the config token).

## Registering the image

Once template 9002 exists, add the image row (already in `scripts/seed_dev.py`; on a live DB):

```python
Image(slug="web-2404", name="Push-to-deploy (Caddy + Node)", distro="ubuntu",
      version="24.04", template_vmid=9002, min_disk_gb=10, status="active")
```

The control plane keys the Deploy surfacing off the slug `web-2404`
(`app/service.DEPLOY_IMAGE_SLUG`), so the slug must match.

## Limits (by design)

No control-plane builds, no preview deploys, no per-deploy rollback, no build caching beyond
`npm ci`. If a build fails, the previous release stays live and the error prints to the pusher's
terminal. For anything heavier, use a plain server image and run your own pipeline.
