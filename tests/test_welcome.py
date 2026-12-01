"""Onboarding: the expectations click-through on /join, the /welcome setup guide (key → first
server → what next), the collapsed advanced options on /new, and the copy/CSS changes that came
with them (no beta/money wording, phone-width nav rule, tab-strip scroll cue)."""

from sqlalchemy import select

from app import security
from app.models import Instance, Invite, SshKey, User

ED = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHYhjB2QPrh2unir8O8cytTh4a5Fud4Hh5ElrgJrYxEr test@warpyard"


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    r = client.post("/login", data={"email": user.email, "password": "pw12345678"})
    assert r.status_code in (200, 303)


def _invite(db):
    inv = Invite(token="tok-welcome-1", note="colleague")
    db.add(inv)
    db.commit()
    return inv


# ── join: expectations click-through ──


def test_join_page_shows_expectations_and_checkbox(client, db):
    _invite(db)
    html = client.get("/join/tok-welcome-1").text
    assert "Expectations" in html and 'name="accept"' in html
    assert "No cryptocurrency mining" in html and "best-effort" in html


def test_join_without_acceptance_rerenders(client, db):
    _invite(db)
    r = client.post("/join/tok-welcome-1", data={"email": "new@example.com", "password": "harbor12345"})
    assert r.status_code == 422 and "read the expectations" in r.text
    assert 'value="new@example.com"' in r.text  # typed email kept
    assert db.scalar(select(User).where(User.email == "new@example.com")) is None


def test_join_with_acceptance_creates_account_and_redirects_to_welcome(client, db, seeded):
    _invite(db)
    r = client.post(
        "/join/tok-welcome-1",
        data={"email": "new@example.com", "password": "harbor12345", "accept": "on"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/welcome"
    assert db.scalar(select(User).where(User.email == "new@example.com"))
    # brand-new user: step 1 (access), with the per-OS key how-to and the skip path
    html = client.get("/welcome").text
    assert "How to create a key" in html and "ssh-keygen -t ed25519" in html
    assert 'action="/welcome/key"' in html and "browser console" in html
    assert 'href="/welcome?step=2"' in html


def test_welcome_requires_login(client, db):
    r = client.get("/welcome", follow_redirects=False)
    assert r.status_code == 303 and "/login" in r.headers["location"]


# ── welcome step 1: key add reuses service.add_ssh_key validation ──


def test_welcome_key_rejects_garbage_and_accepts_real_key(client, db, seeded):
    _login(client, db, seeded["user"])
    r = client.post("/welcome/key", data={"name": "laptop", "public_key": "not a key"})
    assert r.status_code == 422 and "valid SSH public key" in r.text
    assert db.scalar(select(SshKey)) is None
    r = client.post("/welcome/key", data={"name": "laptop", "public_key": ED}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/welcome?step=2"
    k = db.scalar(select(SshKey))
    assert k.name == "laptop" and k.user_id == seeded["user"].id
    # step 1 revisited lists the key
    assert "laptop" in client.get("/welcome?step=1").text


# ── welcome step 2: simplified create → service.create_server ──


def test_welcome_step2_lists_curated_images(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/welcome?step=2").text
    assert "Blank Linux server" in html and 'value="ubuntu-24.04"' in html
    assert 'action="/welcome/server"' in html and 'href="/new"' in html
    # the recommended plan is shown per image (seeded image has none → cheapest that fits)
    assert "1 vCPU · 1 GB RAM · 20 GB disk" in html


def test_welcome_creates_server_then_shows_what_next(client, db, seeded):
    _login(client, db, seeded["user"])
    # bad name → same rule as the full form, re-rendered on step 2
    r = client.post("/welcome/server", data={"label": "Bad Name!", "image": "ubuntu-24.04"})
    assert r.status_code == 422 and "lowercase" in r.text.lower() and 'action="/welcome/server"' in r.text
    # unknown image → clear error, nothing created
    r = client.post("/welcome/server", data={"label": "first", "image": "nope"})
    assert r.status_code == 422 and "Pick an image" in r.text
    assert db.scalar(select(Instance)) is None

    r = client.post("/welcome/server", data={"label": "first", "image": "ubuntu-24.04"}, follow_redirects=False)
    assert r.status_code == 303
    i = db.scalar(select(Instance).where(Instance.label == "first"))
    assert i and r.headers["location"] == f"/servers/{i.id}"
    assert i.plan.slug == "wy-1-1"  # recommended/cheapest-fitting plan, chosen server-side
    assert i.tls_passthrough is True and i.encrypted is False and not i.user_data  # platform defaults

    # step 3 panel on the new server's page, dismissible
    html = client.get(f"/servers/{i.id}").text
    assert 'id="welcome-next"' in html and "Setup guide · 3 of 3" in html and "Open console" in html
    r = client.post("/welcome/done", data={"next": f"/servers/{i.id}"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/servers/{i.id}"
    assert 'id="welcome-next"' not in client.get(f"/servers/{i.id}").text

    # with a server, /welcome only ever shows step 3 — even when asked for step 1
    html = client.get("/welcome?step=1").text
    assert 'class="on"><span class="step-n">3</span>' in html
    assert 'action="/welcome/key"' not in html and "Platform handbook" in html


def test_welcome_done_rejects_offsite_redirect(client, db, seeded):
    _login(client, db, seeded["user"])
    r = client.post("/welcome/done", data={"next": "https://evil.example"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_setup_guide_links(client, db, seeded):
    _login(client, db, seeded["user"])
    assert 'href="/welcome"' in client.get("/").text  # dashboard empty state
    assert 'href="/welcome"' in client.get("/account").text


# ── create form: advanced options collapsed, quota/plaintext sentences gone from the default path ──


def test_new_form_advanced_collapsed(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/new").text
    assert (
        '<details class="step adv" id="advanced"' in html and '<details class="step adv" id="advanced" open' not in html
    )
    assert 'name="tls_e2e"' in html and 'name="encrypt"' in html and 'name="user_data"' in html
    assert "in the clear" not in html
    # the quota clause survives only inside the expander (ops still see the number)
    assert html.index("50 new certificates per week") > html.index('id="advanced"')
    # a rejected cloud-config re-renders with the expander open so the error is visible
    r = client.post(
        "/new", data={"label": "web1", "plan": "wy-1-1", "image": "ubuntu-24.04", "user_data": "hostname: x"}
    )
    assert r.status_code == 422 and 'id="advanced" open' in r.text


# ── handbook + wording ──


def test_platform_docs_expectations_and_containers(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/docs/platform").text
    assert 'id="expectations"' in html and "No cryptocurrency mining" in html
    assert "shares the host's Linux kernel" in html and "not a container" not in html
    assert "they'll feel you" not in html and "the works" not in html
    assert "mailto:admin@example.com" in html


def test_no_beta_wording_on_server_page(client, db, seeded):
    _login(client, db, seeded["user"])
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label="web1",
        hostname="web1.warpyard.test",
        status="running",
        vmid=91000,
    )
    db.add(i)
    db.commit()
    html = client.get(f"/servers/{i.id}").text
    assert "Free during beta" not in html and "beta" not in html.lower()
    assert 'id="welcome-next"' not in html  # not the guide's server → no panel
    # tab strip: the scroll cue hook on the tab list (wy.js sets data-more; wy.css draws the fade)
    assert 'role="tablist" aria-label="Server sections" data-wy-scroll-cue' in html and 'data-wy-tabs="server"' in html


def test_shell_has_mobile_navigation(client, db, seeded):
    """The console shell: a skip link, the sidebar, the toggle that collapses it (or opens the
    sheet below 1024 px) and the mobile navigation sheet; the old inline styles and helpers are gone."""
    _login(client, db, seeded["user"])
    html = client.get("/").text
    assert 'class="wy-skip" href="#main"' in html and 'class="wy-sidebar"' in html
    assert "data-wy-sidebar-toggle" in html and 'id="wy-sidebar-sheet"' in html
    assert "nav.crumbs" not in html and "function wyScrollCue" not in html  # wy.js [data-wy-scroll-cue] replaced it
    assert "<style" not in html and 'class="copy' not in html  # no per-page CSS or old copy widgets left in the shell
