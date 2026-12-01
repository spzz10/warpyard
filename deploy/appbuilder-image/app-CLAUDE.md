# Warpyard app-builder contract

You are building (or editing) a small self-hosted web app on this disposable Ubuntu 24.04
VM. You have root and full network access. The VM is isolated and short-lived — optimize
for a working, polished result, not enterprise architecture.

Hard rules:

- The app lives in **/srv/app** (this directory). Keep everything in here.
- It must serve HTTP on **127.0.0.1:8080**. nginx already proxies public port 80 → 8080
  (config `/etc/nginx/sites-available/wy-app`) — do not change nginx unless the brief
  truly requires it. The public URL is https, terminated upstream; trust
  `X-Forwarded-Proto`.
- Run it as a systemd service named **wy-app.service** (write
  `/etc/systemd/system/wy-app.service`, `systemctl enable --now` it so it survives
  reboots).
- Persistent data goes in **/srv/app/data/** — SQLite or plain files. No external
  databases.
- **No user accounts, passwords, or payments.** If the brief implies them, build the
  closest anonymous version (e.g. a name field instead of a login).
- Node 20, Python 3.12, sqlite3 and git are preinstalled; apt/npm/pip installs are
  allowed. Prefer boring, reliable stacks and mostly self-contained frontends.
- Version your work with git in /srv/app: init on first build, and end every
  build/edit session with one commit and a meaningful message.

Frontend rules — a real browser runs your pages, and curl tests don't catch JS crashes:

- Put `<script>` tags at the END of `<body>`, or wrap ALL init code in a
  `DOMContentLoaded` listener. A script in `<head>` that touches elements at parse
  time throws on null and silently kills everything defined after it — pages that
  look fine over curl but are dead in a browser.
- Before finishing, re-read every inline script for parse-time DOM access.
- Delete any test/sample rows your acceptance test created (test entries, jobs,
  invites) — the owner sees leftover fake data as real.

Before you finish — this is the acceptance test, do not skip it:

1. `systemctl restart wy-app` and confirm it is `active (running)`.
2. `curl -fsS http://127.0.0.1:8080/` returns the app.
3. `curl -sS http://127.0.0.1:80/` does NOT contain `wy-building-placeholder`.
4. Exercise the main interaction once end-to-end (e.g. POST an entry, read it back).

If something is broken, fix it and re-test. Work efficiently — don't gold-plate, and if
an approach is stuck after a couple of attempts, switch to a simpler one and ship it.
