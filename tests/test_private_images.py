"""Private images ("save server as image"): limits, ownership/visibility, the image.save job's
success / failure / resume paths against a fake ProxmoxClient, and the delete guards."""

import pytest
from sqlalchemy import select

import app.jobs.handlers as handlers
import app.proxmox as proxmox_mod
from app import reconciler, security, service, states
from app.api_auth import generate_key
from app.config import get_settings
from app.models import ApiKey, Event, Image, Instance, Job, User
from app.proxmox import ProxmoxError


def _server(db, seeded, label="src", status="running", vmid=90001, **kw):
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label=label,
        vmid=vmid,
        **kw,
    )
    i.status = status
    db.add(i)
    db.commit()
    return i


def _other_user(db):
    u = User(email="other@example.com")
    db.add(u)
    db.commit()
    return u


class FakePx:
    """Records every call; `templated`/`existing` model what is on the node. Shared by every
    role (the handler and the service both construct their own client)."""

    calls: list = []
    existing: set = set()  # vmids that answer vm_config
    templated: set = set()  # vmids whose config says template=1
    snapshots: set = set()  # (vmid, name)
    fail_on: str | None = None  # a call name that raises ProxmoxError
    delete_error: ProxmoxError | None = None
    next_vmid = 90500

    def __init__(self, role="config"):
        self.role = role

    def _rec(self, _call, **kw):
        FakePx.calls.append((_call, kw))
        if FakePx.fail_on == _call:
            raise ProxmoxError(f"{_call} -> 500: boom")
        return "UPID:fake"

    def pool_vmids(self):
        return set(FakePx.existing)

    def vm_config(self, vmid, vt="qemu"):
        self._rec("vm_config", vmid=vmid)
        if vmid not in FakePx.existing:
            raise ProxmoxError(f"Configuration file 'nodes/x/qemu-server/{vmid}.conf' does not exist")
        return {"template": 1} if vmid in FakePx.templated else {"name": "x"}

    def list_snapshots(self, vmid, vt="qemu"):
        return [{"name": n} for (v, n) in FakePx.snapshots if v == vmid] + [{"name": "current"}]

    def snapshot(self, vmid, name, description="", vt="qemu"):
        out = self._rec("snapshot", vmid=vmid, name=name)
        FakePx.snapshots.add((vmid, name))
        return out

    def delete_snapshot(self, vmid, name, vt="qemu"):
        FakePx.snapshots.discard((vmid, name))
        return self._rec("delete_snapshot", vmid=vmid, name=name)

    def clone(self, template_vmid, new_vmid, name, full=True, storage=None, snapname=None):
        out = self._rec(
            "clone", src=template_vmid, new_vmid=new_vmid, name=name, full=full, storage=storage, snapname=snapname
        )
        FakePx.existing.add(new_vmid)
        return out

    def set_config(self, vmid, vt="qemu", **config):
        return self._rec("set_config", vmid=vmid, **config)

    def make_template(self, vmid):
        out = self._rec("make_template", vmid=vmid)
        FakePx.templated.add(vmid)
        return out

    def task_status(self, upid):
        return {"status": "stopped", "exitstatus": "OK"}

    def wait_task(self, upid, timeout=120.0):
        return None

    def delete(self, vmid, vt="qemu"):
        if FakePx.delete_error is not None:
            FakePx.calls.append(("delete", {"vmid": vmid}))
            raise FakePx.delete_error
        FakePx.existing.discard(vmid)
        FakePx.templated.discard(vmid)
        return self._rec("delete", vmid=vmid)


@pytest.fixture()
def px(monkeypatch):
    FakePx.calls, FakePx.existing, FakePx.templated, FakePx.snapshots = [], set(), set(), set()
    FakePx.fail_on, FakePx.delete_error = None, None
    monkeypatch.setattr(handlers, "ProxmoxClient", FakePx)
    monkeypatch.setattr(proxmox_mod, "ProxmoxClient", FakePx)
    return FakePx


def _calls(px, name):
    return [kw for n, kw in px.calls if n == name]


def _save(db, seeded, inst, name="stack"):
    return service.save_server_image(db, seeded["user"], inst.id, name)


def _run_job(db):
    job = db.scalar(select(Job).where(Job.type == "image.save", Job.status == "queued"))
    assert job is not None
    handlers.image_save(db, job)
    return job


# ── enqueue rules ────────────────────────────────────────────────────────────


def test_save_creates_building_row_and_job(db, seeded):
    inst = _server(db, seeded)
    out = _save(db, seeded, inst, "My-Stack")
    assert out["slug"] == f"u{seeded['user'].id}-my-stack" and out["status"] == "building"
    assert out["private"] is True and out["owner"] == "you"
    im = db.scalar(select(Image).where(Image.slug == out["slug"]))
    assert im.owner_id == seeded["user"].id and im.source_instance_id == inst.id
    assert im.category == "custom" and im.virt == "qemu"
    assert im.min_disk_gb == seeded["plan"].disk_gb  # the copy IS the source disk
    job = db.scalar(select(Job).where(Job.type == "image.save"))
    assert job.instance_id == inst.id and job.payload["image_id"] == im.id
    assert inst.status == "running"  # the source is untouched


@pytest.mark.parametrize("bad", ["", "Bad_Name", "-lead", "a" * 33, "trail-"])
def test_save_rejects_bad_names(db, seeded, bad):
    inst = _server(db, seeded)
    with pytest.raises(service.ServiceError) as e:
        _save(db, seeded, inst, bad)
    assert e.value.status == 422


def test_save_rejects_containers(db, seeded):
    inst = _server(db, seeded, virt="lxc")
    with pytest.raises(service.ServiceError) as e:
        _save(db, seeded, inst)
    assert e.value.status == 422 and "Container" in e.value.message


@pytest.mark.parametrize("status", ["provisioning", "error", "booting", "rebuilding"])
def test_save_requires_running_or_stopped(db, seeded, status):
    inst = _server(db, seeded, status=status)
    with pytest.raises(service.ServiceError) as e:
        _save(db, seeded, inst)
    assert e.value.status == 409


def test_save_allowed_from_stopped(db, seeded):
    inst = _server(db, seeded, status="stopped")
    assert _save(db, seeded, inst)["status"] == "building"


def test_save_limit_counts_every_live_image(db, seeded, monkeypatch):
    monkeypatch.setattr(get_settings(), "MAX_PRIVATE_IMAGES", 2)
    uid = seeded["user"].id
    for n, st in (("a", "active"), ("b", "error")):
        db.add(Image(slug=f"u{uid}-{n}", name=n, distro="x", version="1", template_vmid=0, owner_id=uid, status=st))
    db.add(
        Image(
            slug=f"u{uid}-old-retired-9",
            name="old",
            distro="x",
            version="1",
            template_vmid=0,
            owner_id=uid,
            status="retired",
        )
    )
    db.commit()
    inst = _server(db, seeded)
    with pytest.raises(service.ServiceError) as e:
        _save(db, seeded, inst, "c")
    assert e.value.status == 422 and "limit" in e.value.message.lower()


def test_save_rejects_duplicate_name_and_busy_source(db, seeded):
    inst = _server(db, seeded)
    _save(db, seeded, inst, "web")
    other = _server(db, seeded, label="src2", vmid=90002)
    with pytest.raises(service.ServiceError) as e:
        _save(db, seeded, other, "web")
    assert e.value.status == 409
    # the save job holds the source's one-active-job slot
    with pytest.raises(service.ServiceError) as e:
        service.server_action(db, seeded["user"], inst.id, "reboot")
    assert e.value.status == 409
    # ...and a second save on the same source is refused without leaving a stray row
    with pytest.raises(service.ServiceError):
        _save(db, seeded, inst, "web2")
    assert db.scalar(select(Image).where(Image.slug == f"u{seeded['user'].id}-web2")) is None


# ── visibility / ownership ──────────────────────────────────────────────────


def test_private_images_visible_to_owner_only(db, seeded):
    inst = _server(db, seeded)
    slug = _save(db, seeded, inst, "mine")["slug"]
    mine = {im["slug"]: im for im in service.list_images(db, seeded["user"])}
    assert slug in mine and mine[slug]["status"] == "building" and mine[slug]["owner"] == "you"
    assert mine[seeded["image"].slug]["private"] is False and "owner" not in mine[seeded["image"].slug]
    stranger = _other_user(db)
    theirs = {im["slug"] for im in service.list_images(db, stranger)}
    assert slug not in theirs and seeded["image"].slug in theirs
    assert slug not in {im["slug"] for im in service.list_images(db)}  # anonymous listing = platform only


def test_create_from_private_image_owner_only_and_min_disk(db, seeded):
    uid = seeded["user"].id
    im = Image(
        slug=f"u{uid}-big",
        name="big",
        distro="ubuntu",
        version="24.04",
        template_vmid=90500,
        owner_id=uid,
        category="custom",
        min_disk_gb=80,
    )
    db.add(im)
    db.commit()
    # too small a plan for the saved disk
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, seeded["user"], "from-img", seeded["plan"].slug, im.slug)
    assert e.value.status == 422 and "80 GB" in e.value.message
    out = service.create_server(db, seeded["user"], "from-img", seeded["big_plan"].slug, im.slug)
    assert out["image"] == im.slug
    # somebody else gets the same answer as for a nonexistent slug
    stranger = User(email="s@example.com", max_disk_gb=500)
    db.add(stranger)
    db.commit()
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, stranger, "steal", seeded["big_plan"].slug, im.slug)
    assert e.value.status == 422 and "Unknown" in e.value.message


# ── the image.save job ──────────────────────────────────────────────────────


def test_job_success_path(db, seeded, px):
    inst = _server(db, seeded)
    px.existing.add(inst.vmid)
    slug = _save(db, seeded, inst, "stack")["slug"]
    _run_job(db)
    im = db.scalar(select(Image).where(Image.slug == slug))
    assert im.status == "active" and im.error is None and im.template_vmid >= 90000
    assert im.template_vmid != inst.vmid
    assert not _calls(px, "snapshot")  # PVE refuses clone-from-snapshot with a cloud-init drive
    (clone,) = _calls(px, "clone")
    assert clone.get("snapname") is None
    assert clone["src"] == inst.vmid and clone["new_vmid"] == im.template_vmid
    assert clone["full"] is True and clone["storage"] == get_settings().TENANT_STORAGE
    assert clone["name"] == f"tpl-{slug}"
    (strip,) = _calls(px, "set_config")
    assert strip["vmid"] == im.template_vmid and "sshkeys" in strip["delete"] and "ipconfig0" in strip["delete"]
    assert _calls(px, "make_template") == [{"vmid": im.template_vmid}]
    assert not _calls(px, "delete")
    assert inst.status == "running"
    ev = db.scalar(select(Event).where(Event.action == "image.save", Event.status == "succeeded"))
    assert ev is not None and ev.detail["image"] == slug
    # now it's creatable by the owner
    assert slug in {i["slug"] for i in service.list_images(db, seeded["user"])}


def test_job_failure_marks_image_error_and_cleans_up(db, seeded, px):
    inst = _server(db, seeded)
    px.existing.add(inst.vmid)
    px.fail_on = "make_template"
    slug = _save(db, seeded, inst, "broken")["slug"]
    job = _run_job(db)  # must NOT raise — a dead job would error the source server
    im = db.scalar(select(Image).where(Image.slug == slug))
    assert im.status == "error" and "boom" in im.error and im.template_vmid == 0
    (clone,) = _calls(px, "clone")
    assert _calls(px, "delete") == [{"vmid": clone["new_vmid"]}]  # half-made VM destroyed
    assert clone["new_vmid"] not in px.existing
    assert not px.snapshots  # temp snapshot dropped
    assert inst.status == "running" and job.status != "dead"
    ev = db.scalar(select(Event).where(Event.action == "image.save", Event.status == "failed"))
    assert ev.detail["image"] == slug and "boom" in ev.detail["error"]
    # failed image still counts toward the cap and is deletable (hard-delete: nothing references it)
    assert slug in {i["slug"] for i in service.list_images(db, seeded["user"])}
    service.delete_image(db, seeded["user"], slug)
    assert db.scalar(select(Image).where(Image.slug == slug)) is None


def test_job_resumes_when_template_already_made(db, seeded, px):
    """A worker restart re-runs the job: an already-templated copy is just activated."""
    inst = _server(db, seeded)
    px.existing.add(inst.vmid)
    slug = _save(db, seeded, inst, "resume")["slug"]
    im = db.scalar(select(Image).where(Image.slug == slug))
    im.template_vmid = 90777
    db.commit()
    px.existing.add(90777)
    px.templated.add(90777)
    _run_job(db)
    assert im.status == "active" and im.template_vmid == 90777
    assert not _calls(px, "clone") and not _calls(px, "make_template") and not _calls(px, "snapshot")


def test_job_noop_when_image_already_settled(db, seeded, px):
    inst = _server(db, seeded)
    slug = _save(db, seeded, inst, "done")["slug"]
    im = db.scalar(select(Image).where(Image.slug == slug))
    im.status = "active"
    db.commit()
    _run_job(db)
    assert not px.calls


def test_job_fails_cleanly_when_source_destroyed(db, seeded, px):
    inst = _server(db, seeded)
    slug = _save(db, seeded, inst, "gone")["slug"]
    inst.status = "destroyed"
    inst.vmid = None
    db.commit()
    _run_job(db)
    im = db.scalar(select(Image).where(Image.slug == slug))
    assert im.status == "error" and "gone" in im.error


def test_pick_vmid_skips_private_template_vmids(db, seeded, px):
    uid = seeded["user"].id
    db.add(Image(slug=f"u{uid}-t", name="t", distro="x", version="1", template_vmid=90000, owner_id=uid))
    db.commit()
    assert handlers._pick_vmid(px("config"), db) == 90001


def test_reconciler_does_not_flag_private_templates(db, seeded, px):
    uid = seeded["user"].id
    db.add(Image(slug=f"u{uid}-t", name="t", distro="x", version="1", template_vmid=90600, owner_id=uid))
    db.commit()
    px.existing.update({90600, 90601})
    kinds = {(f["kind"], f.get("vmid")) for f in reconciler.reconcile(db, px("config"))}
    assert ("orphaned-in-proxmox", 90601) in kinds and ("orphaned-in-proxmox", 90600) not in kinds


# ── delete guards ───────────────────────────────────────────────────────────


def _private(db, seeded, name="img", status="active", vmid=90500):
    uid = seeded["user"].id
    im = Image(
        slug=f"u{uid}-{name}",
        name=name,
        distro="x",
        version="1",
        template_vmid=vmid,
        owner_id=uid,
        status=status,
        category="custom",
    )
    db.add(im)
    db.commit()
    return im


def test_delete_refused_while_building_or_in_use(db, seeded, px):
    building = _private(db, seeded, "b", status="building")
    with pytest.raises(service.ServiceError) as e:
        service.delete_image(db, seeded["user"], building.slug)
    assert e.value.status == 409
    im = _private(db, seeded, "used", vmid=90501)
    child = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=im.id, label="child", vmid=90002)
    child.status = "stopped"
    db.add(child)
    db.commit()
    with pytest.raises(service.ServiceError) as e:
        service.delete_image(db, seeded["user"], im.slug)
    assert e.value.status == 409 and "child" in e.value.message
    assert not _calls(px, "delete")


def test_delete_hard_deletes_unreferenced_and_retires_referenced(db, seeded, px):
    fresh = _private(db, seeded, "fresh", vmid=90502)
    px.existing.add(90502)
    out = service.delete_image(db, seeded["user"], fresh.slug)
    assert out["status"] == "deleted" and _calls(px, "delete") == [{"vmid": 90502}]
    assert db.scalar(select(Image).where(Image.slug == out["slug"])) is None

    im = _private(db, seeded, "ref", vmid=90503)
    dead = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=im.id, label="old")
    dead.status = "destroyed"
    db.add(dead)
    db.commit()
    slug = im.slug
    service.delete_image(db, seeded["user"], slug)
    db.refresh(im)
    assert im.status == "retired" and im.template_vmid == 0 and im.slug == f"{slug}-retired-{im.id}"
    assert dead.image_id == im.id  # FK intact
    assert slug not in {i["slug"] for i in service.list_images(db, seeded["user"])}
    # the name is free again
    inst = _server(db, seeded)
    assert _save(db, seeded, inst, "ref")["slug"] == slug


def test_delete_tolerates_missing_template_but_not_other_errors(db, seeded, px):
    im = _private(db, seeded, "missing", vmid=90504)
    px.delete_error = ProxmoxError("Configuration file 'nodes/x/qemu-server/90504.conf' does not exist")
    service.delete_image(db, seeded["user"], im.slug)  # already gone on the node: fine
    im2 = _private(db, seeded, "stuck", vmid=90505)
    px.delete_error = ProxmoxError("500: base volume 'vmpool-enc:base-90505-disk-0' is still in use")
    with pytest.raises(service.ServiceError) as e:
        service.delete_image(db, seeded["user"], im2.slug)
    assert e.value.status == 502
    db.refresh(im2)
    assert im2.status == "active"  # untouched


def test_delete_ownership(db, seeded, px):
    im = _private(db, seeded, "notyours")
    stranger = _other_user(db)
    with pytest.raises(service.ServiceError) as e:
        service.delete_image(db, stranger, im.slug)
    assert e.value.status == 404


# ── REST + web surfaces ─────────────────────────────────────────────────────


@pytest.fixture()
def api(db, seeded):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


def test_rest_save_list_delete(client, db, seeded, api, px):
    inst = _server(db, seeded)
    r = client.post(f"/api/v1/servers/{inst.id}/save-image", json={"name": "api-img"}, headers=api)
    assert r.status_code == 202, r.text
    slug = r.json()["slug"]
    listed = {i["slug"]: i for i in client.get("/api/v1/images", headers=api).json()}
    assert listed[slug]["private"] is True and listed[slug]["status"] == "building"
    assert client.delete(f"/api/v1/images/{slug}", headers=api).status_code == 409  # still building
    r = client.post(f"/api/v1/servers/{inst.id}/save-image", json={"name": "BAD NAME"}, headers=api)
    assert r.status_code == 422
    im = db.scalar(select(Image).where(Image.slug == slug))
    im.status = "active"
    db.commit()
    assert client.delete(f"/api/v1/images/{slug}", headers=api).json()["status"] == "deleted"
    assert client.delete(f"/api/v1/images/{slug}", headers=api).status_code == 404


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    r = client.post("/login", data={"email": user.email, "password": "pw12345678"})
    assert r.status_code in (200, 303)


def test_web_pages(client, db, seeded, px):
    inst = _server(db, seeded, hostname="src.warpyard.test")
    im = _private(db, seeded, "webimg")
    _login(client, db, seeded["user"])
    html = client.get(f"/servers/{inst.id}").text
    assert f'action="/servers/{inst.id}/save-image"' in html
    html = client.get("/new").text
    assert "Custom images" in html and f'value="{im.slug}"' in html
    html = client.get("/account").text
    assert 'data-tab="images"' in html and im.slug in html
    # save via the form lands on the account images tab; the row is building
    r = client.post(f"/servers/{inst.id}/save-image", data={"name": "fromweb"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/account#images")
    assert db.scalar(select(Image).where(Image.slug == f"u{seeded['user'].id}-fromweb")).status == "building"
    # another member sees none of it
    stranger = _other_user(db)
    client.get("/logout")
    _login(client, db, stranger)
    html = client.get("/new").text
    assert "Custom images" not in html and im.slug not in html
    assert (
        client.post(f"/account/images/{im.slug}/delete", follow_redirects=False)
        .headers["location"]
        .startswith("/account?imgerr=")
    )
    assert db.get(Image, im.id).status == "active"


def test_state_table_has_image_save():
    assert states.can_enqueue("image.save", states.RUNNING) and states.can_enqueue("image.save", states.STOPPED)
    assert not states.can_enqueue("image.save", states.PROVISIONING)
