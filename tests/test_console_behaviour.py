"""Console behaviour fixes that followed the design overhaul (design/REPORT.md, "Behaviour
changes worth making"): refusals and failures are said instead of swallowed, settings that
save on change announce it, create lands on the new server, admin pages deny the same way,
redirect-after-post where no secret is shown, an errored server explains itself, branded
error pages, and a nonce-based CSP with no eval or inline handlers anywhere."""

import re
from pathlib import Path

import pytest

from app import security, service, settings_store
from app.models import Instance, User

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    r = client.post("/login", data={"email": user.email, "password": "pw12345678"})
    assert r.status_code in (200, 303)


def _server(db, seeded, status="running", **extra):
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label=extra.pop("label", "web1"),
        hostname="web1.warpyard.test",
        status=status,
        vmid=91000,
        **extra,
    )
    db.add(i)
    db.commit()
    return i


def _boom(*_a, **_k):
    raise service.ServiceError(422, "The hypervisor said no.")


# ---- power actions: a refusal is an error with a sentence (wy.js shows it as a toast)


def test_power_action_in_the_wrong_state_is_refused_with_a_reason(client, db, seeded):
    i = _server(db, seeded, status="provisioning")
    _login(client, db, seeded["user"])
    r = client.post(f"/servers/{i.id}/stop")
    assert r.status_code == 409 and "web1 is creating" in r.text and "Try again" in r.text


def test_power_action_while_another_job_runs_is_refused(client, db, seeded, monkeypatch):
    from app.jobs import queue

    i = _server(db, seeded)
    _login(client, db, seeded["user"])

    def conflict(*_a, **_k):
        raise queue.JobConflict("busy")

    monkeypatch.setattr(queue, "enqueue", conflict)
    r = client.post(f"/servers/{i.id}/reboot")
    assert r.status_code == 409 and "Another action is still running" in r.text


def test_power_action_that_runs_still_returns_the_row(client, db, seeded):
    i = _server(db, seeded)
    _login(client, db, seeded["user"])
    r = client.post(f"/servers/{i.id}/reboot")
    assert r.status_code == 200 and f'id="server-{i.id}"' in r.text


# ---- create lands on the new server


def test_create_redirects_to_the_new_server(client, db, seeded):
    _login(client, db, seeded["user"])
    r = client.post(
        "/new",
        data={"label": "fresh", "plan": seeded["plan"].slug, "image": seeded["image"].slug},
        follow_redirects=False,
    )
    new = db.query(Instance).filter_by(label="fresh").one()
    assert r.status_code == 303 and r.headers["location"] == f"/servers/{new.id}"


# ---- failures are said, not swallowed


@pytest.mark.parametrize(
    ("path", "target", "data", "key", "tab"),
    [
        ("snapshot", "create_snapshot", {"name": "x"}, "ierr", "snapshots"),
        ("snapshot/x/delete", "delete_snapshot", {}, "ierr", "snapshots"),
        ("snapshot/x/rollback", "rollback_snapshot", {}, "ierr", "snapshots"),
        ("auto-snapshots", "set_auto_snapshots", {"enabled": "on"}, "ierr", "snapshots"),
        ("backups/toggle", "set_backups", {}, "berr", "backups"),
        ("backups/now", "backup_now", {}, "berr", "backups"),
        ("restart-schedule", "set_restart_schedule", {"enabled": "on", "at": "04:00"}, "perr", "access"),
        ("autosleep", "set_autosleep", {"enabled": "on", "days": "7"}, "perr", "access"),
        ("previews", "set_previews", {"enabled": "on"}, "aerr", "addons"),
        ("gate", "set_gate", {"enabled": "on"}, "perr", "access"),
        ("ports/delete", "close_port", {"mapping_id": "1"}, "perr", "access"),
        ("domains/delete", "remove_domain", {"hostname": "a.example"}, "derr", "domains"),
        ("monitor/delete", "disable_monitoring", {}, "merr", "monitoring"),
    ],
)
def test_a_failed_server_setting_redirects_with_its_error(
    client, db, seeded, monkeypatch, path, target, data, key, tab
):
    i = _server(db, seeded)
    _login(client, db, seeded["user"])
    monkeypatch.setattr(service, target, _boom)
    r = client.post(f"/servers/{i.id}/{path}", data=data, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith(f"/servers/{i.id}?{key}=The%20hypervisor%20said%20no.")
    assert r.headers["location"].endswith(f"#{tab}")


def test_backup_errors_show_on_the_backups_tab_only(client, db, seeded):
    i = _server(db, seeded)
    _login(client, db, seeded["user"])
    html = client.get(f"/servers/{i.id}?berr=Backup%20storage%20is%20full.").text
    backups = html[html.index('id="pane-backups"') :]
    domains = html[html.index('id="pane-domains"') : html.index('id="pane-addons"')]
    assert "Backup storage is full." in backups and "Backup storage is full." not in domains


def test_a_failed_snapshot_listing_is_said_not_shown_as_empty(client, db, seeded, monkeypatch):
    i = _server(db, seeded)
    _login(client, db, seeded["user"])
    monkeypatch.setattr(service, "list_snapshots", _boom)
    html = client.get(f"/servers/{i.id}").text
    assert "load the snapshot list" in html and "No snapshots yet" not in html


# ---- settings that save on change announce it (fixed messages; nothing is echoed)


def test_a_saved_setting_announces_itself(client, db, seeded, monkeypatch):
    i = _server(db, seeded)
    _login(client, db, seeded["user"])
    monkeypatch.setattr(service, "set_autosleep", lambda *a, **k: None)
    r = client.post(f"/servers/{i.id}/autosleep", data={"enabled": "on", "days": "7"}, follow_redirects=False)
    assert r.headers["location"] == f"/servers/{i.id}?saved=autosleep#access"
    html = client.get(f"/servers/{i.id}?saved=autosleep").text
    assert 'data-wy-toast="success" hidden>Auto-sleep saved.' in html
    assert "<script>alert(1)</script>" not in client.get(f"/servers/{i.id}?saved=<script>alert(1)</script>").text


def test_auto_save_controls_say_so_and_use_no_inline_handlers(client, db, seeded):
    i = _server(db, seeded, restart_enabled=True)
    _login(client, db, seeded["user"])
    html = client.get(f"/servers/{i.id}").text
    assert html.count("data-wy-autosubmit") >= 4 and "Saves as soon as you change it." in html
    assert "onchange=" not in html
    r = client.post("/account/private-network", data={"enabled": "on"}, follow_redirects=False)
    assert r.headers["location"] == "/account?saved=private-network"
    assert "Private network saved." in client.get("/account?saved=private-network").text


# ---- redirect after post where no secret is shown


def test_password_change_redirects_after_success(client, db, seeded):
    _login(client, db, seeded["user"])
    r = client.post(
        "/account/password", data={"current": "pw12345678", "new": "a-new-passphrase"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/account?pwok=1#account"
    assert "Password updated." in client.get("/account?pwok=1").text
    bad = client.post("/account/password", data={"current": "wrong", "new": "whatever-long"})
    assert bad.status_code == 422 and "current password" in bad.text


def test_two_factor_off_redirects_after_success(client, db, seeded, monkeypatch):
    from app import twofactor

    _login(client, db, seeded["user"])
    monkeypatch.setattr(twofactor, "is_enabled", lambda u: True)
    monkeypatch.setattr(twofactor, "verify_any", lambda u, c: "totp")
    monkeypatch.setattr(twofactor, "disable", lambda u: None)
    r = client.post("/account/2fa/disable", data={"code": "123456"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account?secok=off#security"
    monkeypatch.setattr(twofactor, "is_enabled", lambda u: False)
    assert "Two-factor authentication is off." in client.get("/account?secok=off").text


# ---- admin pages deny the same way; errors are branded pages


def test_admin_fragments_and_pages_deny_members_with_a_404(client, db, seeded):
    _login(client, db, seeded["user"])  # not an admin
    r = client.get("/host/overview")
    assert r.status_code == 404 and r.text == "Not found"
    for path in ("/invites", "/host", "/people"):
        assert client.get(path).status_code == 404
    assert client.post("/invites", data={"email": "a@x.com"}).status_code == 404


def test_invites_off_is_a_branded_page(client, db, seeded):
    settings_store.set(db, "members_can_invite", False)
    _login(client, db, seeded["user"])
    r = client.post("/account/invites", data={"email": "a@x.com"})
    assert r.status_code == 403 and "Invites are off" in r.text and 'class="wy-root"' in r.text


def test_console_for_a_stopped_server_is_a_branded_page(client, db, seeded):
    i = _server(db, seeded, status="stopped")
    _login(client, db, seeded["user"])
    r = client.get(f"/servers/{i.id}/console")
    assert r.status_code == 409 and "Console unavailable" in r.text and "Power it on" in r.text


def test_oauth_with_an_unknown_client_is_a_branded_page(client):
    r = client.get("/oauth/authorize?client_id=nope&redirect_uri=http://x")
    assert r.status_code == 400 and "connect this app" in r.text and 'class="wy-root"' in r.text


def test_unhandled_errors_get_a_branded_page_for_browsers(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app import web
    from app.database import get_db
    from app.main import app as fastapi_app

    def explode(*_a, **_k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(web, "_safe_next", explode)
    fastapi_app.dependency_overrides[get_db] = lambda: db
    try:
        c = TestClient(fastapi_app, base_url="https://testserver", raise_server_exceptions=False)
        page = c.get("/login", headers={"Accept": "text/html"})
        assert page.status_code == 500 and "Something went wrong" in page.text and "kaboom" not in page.text
        api = c.get("/login", headers={"Accept": "application/json"})
        assert api.status_code == 500 and "kaboom" not in api.text
    finally:
        fastapi_app.dependency_overrides.clear()


# ---- an errored server explains itself; the raw job text is for admins


def test_errored_server_shows_a_safe_summary(client, db, seeded):
    raw = "job instance.create dead after 3 attempts: ProxmoxError 500 storage vmpool-enc full"
    i = _server(db, seeded, status="error", error=raw)
    _login(client, db, seeded["user"])
    html = client.get(f"/servers/{i.id}").text
    assert "Something went wrong while creating it after 3 attempts." in html
    assert "ProxmoxError" not in html  # members never see the raw job text
    seeded["user"].is_admin = True
    db.commit()
    assert "ProxmoxError 500 storage vmpool-enc full" in client.get(f"/servers/{i.id}").text


# ---- name pattern the browser can compile (the v flag rejects a bare hyphen in a class)


def test_name_pattern_escapes_the_hyphen(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/new").text
    assert 'pattern="[a-z0-9\\-]+"' in html and 'pattern="[a-z0-9-]+"' not in html


# ---- content security policy


def test_pages_send_a_nonce_csp_and_every_inline_script_carries_it(client, db, seeded):
    i = _server(db, seeded)
    _login(client, db, seeded["user"])
    for path in ("/", "/new", f"/servers/{i.id}", "/account"):
        r = client.get(path)
        csp = r.headers["content-security-policy"]
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        assert "'unsafe-eval'" not in csp and "script-src 'self' 'nonce-" in csp and "frame-ancestors 'none'" in csp
        assert "http://localhost:*" in csp  # the OAuth completion page pings a loopback client's callback
        inline = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", r.text)
        assert inline, path
        assert all(f'nonce="{nonce}"' in attrs for attrs in inline), (path, inline)
    assert client.get("/").headers["content-security-policy"] != client.get("/").headers["content-security-policy"]


def test_templates_need_no_eval_and_no_inline_handlers():
    """The CSP forbids eval and inline event handlers: no on*= attributes, no hx-on, no htmx
    trigger filters ([...] conditions are evaluated with Function)."""
    bad = []
    for f in sorted(TEMPLATES.rglob("*.html")):
        text = f.read_text()
        for pattern in (r"\son[a-z]+=\"", r"hx-on[:-]", r"hx-trigger=\"[^\"]*\[", r"hx-vals=\"js:", r"javascript:"):
            bad += [f"{f.relative_to(TEMPLATES)}: {m.group(0)}" for m in re.finditer(pattern, text)]
    assert not bad, bad


def test_the_admin_account_is_unaffected_by_member_denials(client, db, seeded):
    admin = User(email="admin@warpyard.test", is_admin=True)
    db.add(admin)
    db.commit()
    _login(client, db, admin)
    assert client.get("/invites").status_code == 200
