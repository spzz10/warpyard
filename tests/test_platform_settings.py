"""Platform settings (People → Platform): the settings store, and the three switches'
effects — members_can_invite, the maintenance banner, and read-only mode."""

import pytest
from sqlalchemy import select

from app import security, service, settings_store
from app.api_auth import generate_key
from app.models import ApiKey, Event, Instance, Invite, Job, User

PW = "pw12345678"


def _login(client, db, user):
    user.password_hash = security.hash_password(PW)
    db.commit()
    r = client.post("/login", data={"email": user.email, "password": PW}, follow_redirects=False)
    assert r.status_code == 303


@pytest.fixture()
def admin(db):
    u = User(email="admin@warpyard.test", password_hash=security.hash_password(PW), is_admin=True)
    db.add(u)
    db.commit()
    return u


def _api_key(db, user):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=user.id, name="k", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


# ── the store ───────────────────────────────────────────────────────────────────
def test_store_defaults_set_and_cache(db):
    assert settings_store.get("members_can_invite") is True
    assert settings_store.get("maintenance_message") == ""
    assert settings_store.get("read_only") is False
    assert settings_store.get("nope", default="x") == "x"
    settings_store.set(db, "read_only", True)
    assert settings_store.get("read_only") is True
    # cached: a change written behind the store's back isn't seen until the cache expires
    row = db.get(settings_store.PlatformSetting, "read_only")
    row.value = "false"
    db.commit()
    assert settings_store.get("read_only") is True
    settings_store.reset()
    assert settings_store.get("read_only") is False
    core = {k: v for k, v in settings_store.all_settings().items() if not k.startswith("feature_")}
    assert core == {"members_can_invite": True, "maintenance_message": "", "read_only": False}
    # feature flags all default to off
    assert all(v is False for k, v in settings_store.all_settings().items() if k.startswith("feature_"))
    assert set(settings_store.FEATURES) == {k for k in settings_store.DEFAULTS if k.startswith("feature_")}


def test_admin_edits_platform_settings(client, db, seeded, admin):
    _login(client, db, admin)
    r = client.post(
        "/people/platform",
        data={"maintenance_message": "  Disk swap tonight  ", "read_only": "on"},  # members_can_invite unchecked
        follow_redirects=False,
    )
    assert r.status_code == 303 and "ok=platform" in r.headers["location"]
    core = {k: v for k, v in settings_store.all_settings().items() if not k.startswith("feature_")}
    assert core == {
        "members_can_invite": False,
        "maintenance_message": "Disk swap tonight",
        "read_only": True,
    }
    ev = db.scalar(select(Event).where(Event.action == "admin.platform.update"))
    assert ev.user_id == admin.id and ev.detail["read_only"] is True
    page = client.get("/people").text
    assert 'name="read_only" checked' in page and 'value="Disk swap tonight"' in page
    # and via the API (partial update)
    hdr = _api_key(db, admin)
    assert client.get("/api/v1/admin/platform", headers=hdr).json()["read_only"] is True
    r = client.put("/api/v1/admin/platform", json={"read_only": False}, headers=hdr)
    core = {k: v for k, v in r.json().items() if not k.startswith("feature_")}
    assert core == {"members_can_invite": False, "maintenance_message": "Disk swap tonight", "read_only": False}
    # members can't touch it
    assert (
        client.put("/api/v1/admin/platform", json={"read_only": True}, headers=_api_key(db, seeded["user"])).status_code
        == 403
    )


# ── members_can_invite ──────────────────────────────────────────────────────────
def test_members_can_invite_off_hides_tab_and_blocks_post(client, db, seeded, admin):
    member = seeded["user"]
    _login(client, db, member)
    assert 'id="tab-invites"' in client.get("/account").text  # default: on
    settings_store.set(db, "members_can_invite", False)
    page = client.get("/account").text
    assert 'id="tab-invites"' not in page and "/account/invites" not in page
    assert client.post("/account/invites", data={}).status_code == 403
    assert db.query(Invite).filter_by(created_by=member.id).count() == 0
    # admins are unaffected
    _login(client, db, admin)
    assert 'id="tab-invites"' in client.get("/account").text
    assert client.post("/account/invites", data={}, follow_redirects=False).status_code == 303
    assert db.query(Invite).filter_by(created_by=admin.id).count() == 1


# ── maintenance banner ──────────────────────────────────────────────────────────
def test_maintenance_banner(client, db, seeded):
    _login(client, db, seeded["user"])
    assert 'class="maint"' not in client.get("/").text
    settings_store.set(db, "maintenance_message", "Host reboot at 03:00 UTC")
    for path in ("/", "/account", "/new", "/docs"):  # /host is admin-only now
        page = client.get(path).text
        assert 'class="maint"' in page and "Host reboot at 03:00 UTC" in page, path
    assert "Changes are paused" not in client.get("/").text
    settings_store.set(db, "read_only", True)
    assert "Changes are paused" in client.get("/").text
    # read-only with no message still shows a banner (so nobody wonders why buttons don't work)
    settings_store.set(db, "maintenance_message", "")
    page = client.get("/").text
    assert 'class="maint"' in page and "Changes are paused" in page
    # logged-out pages never show it
    anon = client.__class__(client.app, base_url="https://testserver")
    assert 'class="maint"' not in anon.get("/login").text


# ── read-only mode ──────────────────────────────────────────────────────────────
def _running(db, seeded):
    i = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="s")
    i.status = "running"
    i.vmid = 90001
    db.add(i)
    db.commit()
    return i


def test_read_only_pauses_every_write_but_not_reads(client, db, seeded):
    member = seeded["user"]
    inst = _running(db, seeded)
    settings_store.set(db, "maintenance_message", "Back in 10 minutes.")
    settings_store.set(db, "read_only", True)
    msg = "Warpyard is in maintenance right now — changes are paused. Back in 10 minutes."
    writes = [
        lambda: service.create_server(db, member, "new", seeded["plan"].slug, seeded["image"].slug),
        lambda: service.server_action(db, member, inst.id, "stop"),
        lambda: service.resize_server(db, member, inst.id, seeded["big_plan"].slug),
        lambda: service.set_backups(db, member, inst.id, True),
        lambda: service.backup_now(db, member, inst.id),
        lambda: service.restore_backup(db, member, inst.id, "x"),
        lambda: service.create_snapshot(db, member, inst.id, "s"),
        lambda: service.delete_snapshot(db, member, inst.id, "s"),
        lambda: service.rollback_snapshot(db, member, inst.id, "s"),
        lambda: service.save_server_image(db, member, inst.id, "img"),
        lambda: service.delete_image(db, member, "u1-img"),
        lambda: service.set_restart_schedule(db, member, inst.id, True),
        lambda: service.set_auto_snapshots(db, member, inst.id, False),
        lambda: service.set_autosleep(db, member, inst.id, 3),
        lambda: service.set_previews(db, member, inst.id, True),
        lambda: service.set_gate(db, member, inst.id, True),
        lambda: service.enable_monitoring(db, member, inst.id),
        lambda: service.disable_monitoring(db, member, inst.id),
        lambda: service.set_private_network(db, member, True),
        lambda: service.add_ssh_key(db, member, "k", "ssh-ed25519 AAAA"),
        lambda: service.remove_ssh_key(db, member, 1),
        lambda: service.add_domain(db, member, inst.id, "a.example.com"),
        lambda: service.remove_domain(db, member, inst.id, "a.example.com"),
        lambda: service.open_port(db, member, inst.id, "tcp", 8080),
        lambda: service.close_port(db, member, inst.id, 1),
        lambda: service.enable_ai_key(db, member),
        lambda: service.rotate_ai_key(db, member),
        lambda: service.disable_ai_key(db, member),
    ]
    for fn in writes:
        with pytest.raises(service.ServiceError) as ei:
            fn()
        assert ei.value.status == 503 and ei.value.message == msg
    assert db.scalar(select(Job)) is None
    # reads keep working
    assert service.list_servers(db, member)[0]["id"] == inst.id
    assert service.get_server(db, member, inst.id)["status"] == "running"
    assert service.list_plans(db) and service.list_images(db, member)
    assert service.list_ssh_keys(db, member) == []
    # REST maps it to a 503; GETs are fine
    key = _api_key(db, member)
    r = client.post(f"/api/v1/servers/{inst.id}/actions/stop", headers=key)
    assert r.status_code == 503 and r.json()["detail"] == msg
    assert client.get("/api/v1/servers", headers=key).status_code == 200
    # the web power buttons and resize form (which enqueue directly) are paused too
    _login(client, db, member)
    r = client.post(f"/servers/{inst.id}/stop")  # refused with a sentence the page shows as a toast
    assert r.status_code == 503 and "Changes are paused" in r.text
    r = client.post(f"/servers/{inst.id}/resize", data={"plan": seeded["big_plan"].slug})
    assert r.status_code == 422 and "changes are paused" in r.text
    r = client.post("/new", data={"label": "x", "plan": seeded["plan"].slug, "image": seeded["image"].slug})
    assert r.status_code == 422 and "changes are paused" in r.text
    assert db.scalar(select(Job)) is None
    assert db.scalar(select(Instance).where(Instance.label == "x")) is None
    # switching it off (an admin action, exempt from the guard) restores writes
    settings_store.set(db, "read_only", False)
    assert service.set_auto_snapshots(db, member, inst.id, False)["auto_snapshots"] is False


def test_admin_actions_exempt_from_read_only(db, seeded, admin):
    settings_store.set(db, "read_only", True)
    out = service.admin_update_user(db, admin, seeded["user"].id, max_instances=9)
    assert out["servers"]["max"] == 9
    assert service.admin_set_platform(db, admin, read_only=False)["read_only"] is False
