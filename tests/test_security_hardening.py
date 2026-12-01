"""Security hardening: reserved server names (control plane + edge agent), CSRF protection on
the session-authed surfaces, escaped invite/alert email bodies, and the per-user brake on
job-creating mutations."""

import importlib.util
import os
import pathlib
import re

import pytest
from sqlalchemy import select

from app import config, mailer, ratelimit, security, service
from app.api_auth import generate_key
from app.config import SESSION_COOKIE, get_settings
from app.models import ApiKey, Instance, Invite, Job

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _running(db, seeded, label="s", vmid=90001):
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label=label, vmid=vmid
    )
    i.status = "running"
    db.add(i)
    db.commit()
    return i


def _login(client, db, user, admin=False):
    user.is_admin = admin
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    r = client.post("/login", data={"email": user.email, "password": "pw12345678"}, follow_redirects=False)
    assert r.status_code == 303
    return r


# ── 1. reserved names ─────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["app", "mcp", "edge", "www", "api", "localhost", "gpu", "btc"])
def test_create_server_rejects_reserved_names(db, seeded, name):
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, seeded["user"], name, "wy-1-1", "ubuntu-24.04")
    assert e.value.status == 422 and e.value.message == "That name is reserved."
    assert db.scalar(select(Instance.id)) is None


def test_reserved_names_extra_from_env(db, seeded, monkeypatch):
    monkeypatch.setenv("RESERVED_LABELS_EXTRA", "grafana, Vault ,")
    get_settings.cache_clear()
    try:
        assert {"grafana", "vault"} <= get_settings().reserved_labels()
        with pytest.raises(service.ServiceError, match="reserved"):
            service.create_server(db, seeded["user"], "grafana", "wy-1-1", "ubuntu-24.04")
    finally:
        get_settings.cache_clear()


def test_reserved_names_derived_from_platform_urls(monkeypatch):
    # a re-pointed PUBLIC_URL / MCP_URL / EDGE_HOST under BASE_DOMAIN is covered automatically
    monkeypatch.setenv("PUBLIC_URL", "https://panel.warpyard.test")
    monkeypatch.setenv("MCP_URL", "https://ai.warpyard.test")
    monkeypatch.setenv("EDGE_HOST", "ingress.warpyard.test")
    monkeypatch.setenv("AIHUB_PUBLIC_URL", "https://gpu.warpyard.test/v1")
    get_settings.cache_clear()
    try:
        assert {"panel", "ai", "ingress", "gpu"} <= get_settings().reserved_labels()
        # off-domain platform URLs contribute nothing (no "example" label)
        monkeypatch.setenv("PUBLIC_URL", "https://panel.example.com")
        get_settings.cache_clear()
        assert "panel" not in get_settings().reserved_labels()
    finally:
        get_settings.cache_clear()


def test_every_caddyfile_host_is_reserved():
    """Whatever the edge routes by name must never be creatable as a server."""
    text = (ROOT / "edge" / "Caddyfile").read_text()
    hosts = set(re.findall(r"^([a-z0-9.-]*example\.com) \{", text, re.M))
    assert hosts, "no hosts parsed from edge/Caddyfile"
    labels = {h.removesuffix(".example.com").split(".")[-1] for h in hosts if h != "example.com"}
    assert labels <= config.RESERVED_LABELS, labels - config.RESERVED_LABELS
    assert "warpyard" in config.RESERVED_LABELS  # the apex, too


def test_custom_domain_cannot_be_a_platform_host(db, seeded):
    i = _running(db, seeded)
    for host in ("app.warpyard.test", "warpyard.test", "APP.warpyard.test."):
        with pytest.raises(service.ServiceError, match="reserved"):
            service.add_domain(db, seeded["user"], i.id, host)


# ── 1b. edge agent belt-and-braces ────────────────────────────────────────
@pytest.fixture()
def agent(monkeypatch, tmp_path):
    monkeypatch.setenv("WARPYARD_BASE_DOMAIN", "warpyard.test")
    monkeypatch.setenv("WARPYARD_PLATFORM_HOSTS", "extra.warpyard.test")
    spec = importlib.util.spec_from_file_location("wy_edge_agent", ROOT / "edge" / "warpyard-edge-agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ROUTES_DIR", str(tmp_path / "routes.d"))
    monkeypatch.setattr(mod, "L4_DIR", str(tmp_path / "layer4.d"))
    return mod


def test_agent_platform_hosts_mirror_config(agent):
    assert set(agent.PLATFORM_SUBDOMAINS) == set(config.PLATFORM_SUBDOMAINS)
    assert {"warpyard.test", "app.warpyard.test", "mcp.warpyard.test", "extra.warpyard.test"} <= agent.PLATFORM_HOSTS
    assert agent.is_platform_host("APP.warpyard.test.") and not agent.is_platform_host("blog.warpyard.test")


def test_agent_refuses_platform_host_routes(agent, capsys):
    state = {
        "http": [
            {
                "hostname": "app.warpyard.test",
                "upstream": "10.66.0.9:80",
                "https_upstream": "10.66.0.9:443",
                "passthrough": True,
            },
            {"hostname": "mcp.warpyard.test", "upstream": "10.66.0.9:80", "passthrough": False},
            {
                "hostname": "blog.warpyard.test",
                "upstream": "10.66.0.7:80",
                "https_upstream": "10.66.0.7:443",
                "passthrough": True,
            },
        ]
    }
    assert agent.sync(state) is True
    assert os.listdir(agent.L4_DIR) == ["blog.warpyard.test.l4"]
    assert os.listdir(agent.ROUTES_DIR) == []
    err = capsys.readouterr().err
    assert "app.warpyard.test" in err and "mcp.warpyard.test" in err and "refusing" in err


# ── 2. CSRF ───────────────────────────────────────────────────────────────


def test_session_cookie_is_host_prefixed_lax_secure(client, db, seeded):
    r = _login(client, db, seeded["user"])
    sc = r.headers["set-cookie"]
    assert sc.startswith(SESSION_COOKIE + "=") and SESSION_COOKIE.startswith("__Host-")
    low = sc.lower()
    assert "secure" in low and "samesite=lax" in low and "path=/" in low and "domain=" not in low
    assert client.csrf_token()  # minted at login, before any page render


def test_forms_and_htmx_carry_the_token(client, db, seeded):
    login_html = client.get("/login").text
    tok = client.csrf_token()
    assert tok and f'<input type="hidden" name="_csrf" value="{tok}">' in login_html
    _login(client, db, seeded["user"])
    tok = client.csrf_token()
    home = client.get("/").text
    assert f"""<body class="wy-root" hx-headers='{{"X-CSRF-Token": "{tok}"}}'>""" in home
    # every POST form in the templates carries the hidden field
    for path in (ROOT / "app" / "templates").glob("*.html"):
        src = path.read_text()
        forms = re.findall(r'<form\b[^>]*method="post"[^>]*>', src, re.S | re.I)
        for f in forms:
            assert src.count(f + '<input type="hidden" name="_csrf" value="{{ csrf_token() }}">') >= 1, (path.name, f)


def test_session_post_without_token_is_403(client, db, seeded):
    i = _running(db, seeded)
    _login(client, db, seeded["user"])
    client.auto_csrf = False
    r = client.post(f"/servers/{i.id}/reboot")
    assert r.status_code == 403 and "reload the page" in r.text
    assert db.scalar(select(Job.id)) is None
    r = client.post(f"/servers/{i.id}/reboot", headers={"X-CSRF-Token": "nope"})
    assert r.status_code == 403
    r = client.post(f"/servers/{i.id}/reboot", data={"_csrf": "nope"})
    assert r.status_code == 403
    # JSON clients get a JSON body
    r = client.post(f"/servers/{i.id}/reboot", headers={"Accept": "application/json"})
    assert r.status_code == 403 and r.json()["error"] == "csrf"


def test_session_post_with_header_or_field_works(client, db, seeded):
    i = _running(db, seeded)
    _login(client, db, seeded["user"])
    tok = client.csrf_token()
    client.auto_csrf = False
    r = client.post(f"/servers/{i.id}/reboot", headers={"X-CSRF-Token": tok})  # the HTMX path
    assert r.status_code == 200, r.text
    assert db.scalar(select(Job).where(Job.type == "instance.reboot")) is not None
    # the form-field path (body is consumed by the check and replayed to the handler intact)
    r = client.post(
        "/account/invites", data={"_csrf": tok, "email": "pal@example.com", "note": "hi"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/account#invites", r.text
    inv = db.scalar(select(Invite).where(Invite.created_by == seeded["user"].id))
    assert inv is not None and inv.email == "pal@example.com" and inv.note == "hi"


def test_cross_site_origin_is_rejected_even_with_token(client, db, seeded):
    i = _running(db, seeded)
    _login(client, db, seeded["user"])
    tok = client.csrf_token()
    hdr = {"X-CSRF-Token": tok}
    assert (
        client.post(f"/servers/{i.id}/stop", headers={**hdr, "Origin": "https://evil.warpyard.test"}).status_code == 403
    )
    assert client.post(f"/servers/{i.id}/stop", headers={**hdr, "Origin": "null"}).status_code == 403
    assert (
        client.post(f"/servers/{i.id}/stop", headers={**hdr, "Referer": "https://evil.warpyard.test/x"}).status_code
        == 403
    )
    assert client.post(f"/servers/{i.id}/stop", headers={**hdr, "Origin": "https://testserver"}).status_code == 200
    # the configured dashboard host is us too (uvicorn behind the edge sees the proxied Host)
    r = client.post(f"/servers/{i.id}/start", headers={**hdr, "Origin": "https://app.warpyard.test"})
    assert r.status_code != 403


def test_oauth_consent_requires_token(client, db, seeded):
    _login(client, db, seeded["user"])
    client.auto_csrf = False
    r = client.post(
        "/oauth/authorize",
        data={"client_id": "x", "redirect_uri": "http://127.0.0.1:1/cb", "code_challenge": "c", "decision": "approve"},
    )
    assert r.status_code == 403


def test_bearer_surfaces_are_not_csrf_gated(client, db, seeded):
    _login(client, db, seeded["user"])  # a session cookie is present, like a browser-based agent
    client.auto_csrf = False
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    r = client.post(
        "/api/v1/ssh-keys", json={"name": "k", "public_key": "nope"}, headers={"Authorization": f"Bearer {full}"}
    )
    assert r.status_code != 403  # validation error, not a CSRF refusal
    r = client.post("/oauth/token", data={"grant_type": "x", "code": "c", "code_verifier": "v", "client_id": "i"})
    assert r.status_code == 400 and r.json()["error"] == "unsupported_grant_type"
    assert client.post("/oauth/register", json={"redirect_uris": ["http://127.0.0.1:1/cb"]}).status_code == 201


def test_unauthenticated_login_post_needs_no_token(client, db, seeded):
    client.auto_csrf = False
    seeded["user"].password_hash = security.hash_password("pw12345678")
    db.commit()
    r = client.post("/login", data={"email": seeded["user"].email, "password": "pw12345678"}, follow_redirects=False)
    assert r.status_code == 303
    # ...but once a token exists in the session (the login page was rendered), it's checked
    client.cookies.clear()
    client.get("/login")
    r = client.post("/login", data={"email": seeded["user"].email, "password": "pw12345678"}, follow_redirects=False)
    assert r.status_code == 403


# ── 3. email escaping ─────────────────────────────────────────────────────


def test_invite_email_escapes_note():
    html = mailer._invite_html("https://app.warpyard.test/join/t", '<img src=x onerror=alert(1)> & "q"')
    assert "<img" not in html and "&lt;img src=x onerror=alert(1)&gt; &amp; &quot;q&quot;" in html
    assert "You've been invited to <b>Warpyard</b>." in mailer._invite_html("https://x", None)


def test_alert_and_lifecycle_emails_escape_user_strings(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send_email", lambda to, subject, html, text=None: sent.append(html) or True)
    monkeypatch.setenv("WARPYARD_RESEND_TOKEN", "t")
    assert mailer.send_server_alert(
        "o@example.com", "srv", "srv.warpyard.test", "error", detail="<b>boom</b>", server_id=1
    )
    assert mailer.send_lifecycle_notice(
        "a@example.com", "created", "srv", instance_id=1, vmid=90001, owner="<script>x</script>@example.com"
    )
    assert "<b>boom</b>" not in sent[0] and "&lt;b&gt;boom&lt;/b&gt;" in sent[0]
    assert "<script>" not in sent[1] and "&lt;script&gt;" in sent[1]


# ── 5. per-user mutation brake ────────────────────────────────────────────


def test_mutation_rate_limit_shared_by_every_surface(db, seeded):
    i = _running(db, seeded)
    user = seeded["user"]
    for _ in range(ratelimit.LIMITS["mutate"]):
        assert ratelimit.allow("mutate", f"user:{user.id}")
    with pytest.raises(service.ServiceError) as e:
        service.server_action(db, user, i.id, "reboot")
    assert e.value.status == 429 and "wait a few minutes" in e.value.message
    with pytest.raises(service.ServiceError, match="wait a few minutes"):
        service.create_server(db, user, "fresh", "wy-1-1", "ubuntu-24.04")
    assert db.scalar(select(Job.id)) is None
    ratelimit.reset()
    assert service.server_action(db, user, i.id, "reboot")["status"] == "accepted"


def test_mutation_limit_not_burned_by_validation_errors(db, seeded):
    for _ in range(ratelimit.LIMITS["mutate"] + 5):
        with pytest.raises(service.ServiceError, match="reserved"):
            service.create_server(db, seeded["user"], "app", "wy-1-1", "ubuntu-24.04")
    assert service.create_server(db, seeded["user"], "fine", "wy-1-1", "ubuntu-24.04")["name"] == "fine"


def test_active_job_cap_per_user(db, seeded):
    user = seeded["user"]
    servers = [_running(db, seeded, label=f"s{n}", vmid=90010 + n) for n in range(service.MAX_ACTIVE_JOBS_PER_USER)]
    for s in servers:
        db.add(Job(type="instance.reboot", instance_id=s.id, status="running" if s is servers[0] else "queued"))
    db.commit()
    target = _running(db, seeded, label="t", vmid=90099)
    with pytest.raises(service.ServiceError) as e:
        service.server_action(db, user, target.id, "reboot")
    assert e.value.status == 429 and "in flight" in e.value.message
    # jobs that finished don't count
    for j in db.scalars(select(Job)).all():
        j.status = "succeeded"
    db.commit()
    assert service.server_action(db, user, target.id, "reboot")["status"] == "accepted"


def test_rest_maps_mutation_throttle_to_429(client, db, seeded):
    i = _running(db, seeded)
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    for _ in range(ratelimit.LIMITS["mutate"]):
        ratelimit.allow("mutate", f"user:{seeded['user'].id}")
    r = client.post(f"/api/v1/servers/{i.id}/actions/reboot", headers={"Authorization": f"Bearer {full}"})
    assert r.status_code == 429, r.text
