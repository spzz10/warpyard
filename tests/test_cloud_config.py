"""User-supplied cloud-config: validation, platform/user merge, cicustom building, LXC
rejection, snippet write on create/rebuild + removal on destroy, the SSH snippet writer."""

import pytest
import yaml
from sqlalchemy import select

from app import cloudconfig, ipam, security, service, snippets
from app.models import Image, Instance, IpAddress, Job
from app.proxmox import ProxmoxError

KEYS = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOIS4YFJg9/CmlH4j4aZbDgPdu79JBSfFw44QgvvRDWE alice@laptop"
GOOD = "#cloud-config\npackage_update: true\npackages:\n  - git\n  - htop\nruncmd:\n  - [touch, /root/hello]\n"


# ── validation ───────────────────────────────────────────────────────────────


def test_validate_accepts_mapping_and_normalizes():
    out = cloudconfig.validate_user_data("  " + GOOD.replace("\n", "\r\n") + "  ")
    assert out.startswith("#cloud-config\n") and out.endswith("\n") and "\r" not in out


@pytest.mark.parametrize("text", [None, "", "   \n", "# just a comment\n", "{}"])
def test_validate_empty_is_none(text):
    assert cloudconfig.validate_user_data(text) is None


def test_validate_rejects_non_yaml_and_non_mapping():
    with pytest.raises(cloudconfig.CloudConfigError, match="not valid YAML"):
        cloudconfig.validate_user_data("packages: [git\nruncmd: x")
    with pytest.raises(cloudconfig.CloudConfigError, match="mapping"):
        cloudconfig.validate_user_data("#!/bin/bash\napt-get install -y git")
    with pytest.raises(cloudconfig.CloudConfigError, match="mapping"):
        cloudconfig.validate_user_data("- git\n- htop")


def test_validate_rejects_oversize():
    big = "#cloud-config\nwrite_files:\n  - path: /x\n    content: |\n" + ("      " + "a" * 70 + "\n") * 500
    assert len(big.encode()) > cloudconfig.MAX_USER_DATA_BYTES
    with pytest.raises(cloudconfig.CloudConfigError, match="too large"):
        cloudconfig.validate_user_data(big)


def test_validate_lists_reserved_keys():
    doc = "hostname: evil\nusers:\n  - name: bob\npackages: [git]\nssh_authorized_keys: [x]\n"
    with pytest.raises(cloudconfig.CloudConfigError) as e:
        cloudconfig.validate_user_data(doc)
    msg = str(e.value)
    assert "platform-owned" in msg
    assert "hostname, ssh_authorized_keys, users" in msg  # sorted, all of them, nothing else
    assert "packages" not in msg


@pytest.mark.parametrize("key", sorted(cloudconfig.RESERVED_KEYS))
def test_every_reserved_key_rejected(key):
    with pytest.raises(cloudconfig.CloudConfigError, match=key):
        cloudconfig.validate_user_data(f"{key}: x\n")


def test_validate_rejects_yaml_aliases():
    bomb = "a: &a [x, x]\nb: [*a, *a]\n"
    with pytest.raises(cloudconfig.CloudConfigError, match="alias"):
        cloudconfig.validate_user_data(bomb)


# ── merge + render ───────────────────────────────────────────────────────────


def test_platform_document_matches_pve_generated_user_data():
    doc = cloudconfig.platform_user_data("web1.warpyard.test", KEYS + "\n\nssh-rsa BBB bob\n")
    # exact shape of `qm cloudinit dump <vmid> user` for a tenant VM
    assert list(doc) == [
        "hostname",
        "manage_etc_hosts",
        "fqdn",
        "user",
        "disable_root",
        "ssh_authorized_keys",
        "chpasswd",
        "package_upgrade",
    ]
    assert doc["hostname"] == doc["fqdn"] == "web1"  # short name, no search domain
    assert doc["manage_etc_hosts"] is True and doc["user"] == "root" and doc["disable_root"] is False
    assert doc["ssh_authorized_keys"] == [KEYS, "ssh-rsa BBB bob"]
    assert doc["chpasswd"] == {"expire": False} and doc["package_upgrade"] is True


def test_deep_merge_semantics():
    base = {"a": 1, "l": [1], "d": {"x": 1, "sub": {"k": "v"}}, "keep": True}
    over = {"a": 2, "l": [2, 3], "d": {"y": 2, "sub": {"k2": "v2"}}, "new": "n"}
    out = cloudconfig.deep_merge(base, over)
    assert out["a"] == 2  # scalar: user wins for non-reserved keys
    assert out["l"] == [1, 2, 3]  # lists append
    assert out["d"] == {"x": 1, "y": 2, "sub": {"k": "v", "k2": "v2"}}  # dicts merge recursively
    assert out["keep"] is True and out["new"] == "n"
    assert base["l"] == [1]  # inputs untouched


def test_render_platform_keys_win_user_keys_pass_through():
    user = (
        "hostname: evil\nusers: [bob]\nssh_authorized_keys: [attacker]\n"
        "packages: [git]\nruncmd:\n  - echo hi\nchpasswd:\n  list: ['root:x']\n"
        "package_upgrade: false\ntimezone: UTC\n"
    )
    text = cloudconfig.render_user_data("web1.warpyard.test", KEYS, user)
    assert text.startswith("#cloud-config\n")
    doc = yaml.safe_load(text)
    # platform-owned keys are the platform's even if a (stale/hostile) doc carries them
    assert doc["hostname"] == "web1" and doc["fqdn"] == "web1"
    assert doc["user"] == "root" and "users" not in doc
    assert doc["ssh_authorized_keys"] == [KEYS]
    # everything else flows through; dicts merge, user scalars win
    assert doc["packages"] == ["git"] and doc["runcmd"] == ["echo hi"] and doc["timezone"] == "UTC"
    assert doc["chpasswd"] == {"expire": False, "list": ["root:x"]}
    assert doc["package_upgrade"] is False
    # platform keys come first in the document
    assert list(doc)[:3] == ["hostname", "manage_etc_hosts", "fqdn"]


def test_render_without_user_data_is_pure_platform_doc():
    doc = yaml.safe_load(cloudconfig.render_user_data("x.warpyard.test", KEYS, None))
    assert doc == cloudconfig.platform_user_data("x.warpyard.test", KEYS)


def test_render_preserves_multiline_write_files():
    body = "#!/bin/sh\necho 'a b'\nexit 0\n"
    user = yaml.safe_dump({"write_files": [{"path": "/x.sh", "permissions": "0755", "content": body}]})
    doc = yaml.safe_load(cloudconfig.render_user_data("x.warpyard.test", KEYS, user))
    assert doc["write_files"][0]["content"] == body


# ── cicustom ─────────────────────────────────────────────────────────────────


def test_cicustom_shapes(monkeypatch):
    assert cloudconfig.snippet_name(90007) == "wy-user-90007.yml"
    assert cloudconfig.cicustom(90007, user_data=False, tls=False) is None
    assert cloudconfig.cicustom(90007, user_data=False, tls=True) == "vendor=local:snippets/wy-tls.yml"
    assert cloudconfig.cicustom(90007, user_data=True, tls=False) == "user=local:snippets/wy-user-90007.yml"
    assert (
        cloudconfig.cicustom(90007, user_data=True, tls=True)
        == "user=local:snippets/wy-user-90007.yml,vendor=local:snippets/wy-tls.yml"
    )
    monkeypatch.setattr(service.get_settings(), "SNIPPET_STORAGE", "snips")
    assert cloudconfig.cicustom(1, user_data=True, tls=False) == "user=snips:snippets/wy-user-1.yml"


# ── service / API / web surfaces ─────────────────────────────────────────────


@pytest.fixture()
def ct_image(db):
    im = Image(
        slug="ubuntu-24.04-ct",
        name="Ubuntu 24.04 (Container)",
        distro="ubuntu",
        version="24.04",
        template_vmid=0,
        virt="lxc",
        ostemplate="local:vztmpl/wy-ubuntu-24.04-ct.tar.zst",
        min_disk_gb=8,
    )
    db.add(im)
    db.commit()
    return im


def test_create_stores_validated_user_data(db, seeded):
    out = service.create_server(db, seeded["user"], "cc1", seeded["plan"].slug, seeded["image"].slug, user_data=GOOD)
    i = db.get(Instance, out["id"])
    assert i.user_data == GOOD
    # empty/whitespace means none
    out2 = service.create_server(db, seeded["user"], "cc2", seeded["plan"].slug, seeded["image"].slug, user_data="  \n")
    assert db.get(Instance, out2["id"]).user_data is None


def test_create_rejects_bad_user_data(db, seeded):
    with pytest.raises(service.ServiceError) as e:
        service.create_server(
            db, seeded["user"], "cc3", seeded["plan"].slug, seeded["image"].slug, user_data="hostname: x\npackages: [a]"
        )
    assert e.value.status == 422 and "hostname" in e.value.message
    assert db.scalar(select(Instance).where(Instance.label == "cc3")) is None  # nothing persisted


def test_create_rejects_user_data_for_containers(db, seeded, ct_image):
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, seeded["user"], "cc4", seeded["plan"].slug, ct_image.slug, user_data=GOOD)
    assert e.value.status == 422 and "cloud-init" in e.value.message
    # blank is fine for a container (the form always posts the field)
    service.create_server(db, seeded["user"], "cc5", seeded["plan"].slug, ct_image.slug, user_data="")


def test_rest_create_with_user_data(client, db, seeded):
    from app.api_auth import generate_key
    from app.models import ApiKey

    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    hdr = {"Authorization": f"Bearer {full}"}
    body = {"name": "api1", "plan": "wy-1-1", "image": "ubuntu-24.04", "user_data": "users: [bob]\n"}
    r = client.post("/api/v1/servers", json=body, headers=hdr)
    assert r.status_code == 422 and "users" in r.json()["detail"]
    body["user_data"] = GOOD
    r = client.post("/api/v1/servers", json=body, headers=hdr)
    assert r.status_code == 202, r.text
    assert db.get(Instance, r.json()["id"]).user_data == GOOD


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


def test_web_create_form_and_server_page(client, db, seeded):
    _login(client, db, seeded["user"])
    assert 'name="user_data"' in client.get("/new").text
    form = {"label": "web9", "plan": "wy-1-1", "image": "ubuntu-24.04", "tls_e2e": "on", "user_data": "hostname: x"}
    r = client.post("/new", data=form)
    assert r.status_code == 422 and "hostname" in r.text and "hostname: x</textarea>" in r.text  # input kept
    form["user_data"] = GOOD
    r = client.post("/new", data=form, follow_redirects=False)
    assert r.status_code == 303
    i = db.scalar(select(Instance).where(Instance.label == "web9"))
    assert i.user_data == GOOD
    html = client.get(f"/servers/{i.id}").text
    assert 'id="cloud-config"' in html and "<details" in html and "packages:" in html
    # a server without one shows nothing
    plain = service.create_server(db, seeded["user"], "web8", "wy-1-1", "ubuntu-24.04")
    assert 'id="cloud-config"' not in client.get(f"/servers/{plain['id']}").text


# ── provisioning: snippet write + cicustom, rebuild re-apply, destroy cleanup ──


class FakePx:
    calls: list = []
    existing: set = set()

    def __init__(self, role="config"):
        self.role = role

    def _rec(self, name, **kw):
        FakePx.calls.append((name, kw))
        return "UPID:fake"

    def vm_status(self, vmid, vt="qemu"):
        if vmid not in FakePx.existing:
            raise ProxmoxError("does not exist")
        return {"status": "stopped"}

    def task_status(self, upid):
        return {"status": "stopped", "exitstatus": "OK"}

    def pool_vmids(self):
        return set(FakePx.existing)

    def clone(self, template_vmid, new_vmid, **kw):
        FakePx.existing.add(new_vmid)
        return self._rec("clone", new_vmid=new_vmid)

    def set_cloudinit(self, vmid, **kw):
        return self._rec("set_cloudinit", vmid=vmid, **kw)

    def set_nic(self, *a, **kw):
        return self._rec("set_nic")

    def set_resources(self, *a, **kw):
        return self._rec("set_resources")

    def resize_disk(self, *a, **kw):
        return self._rec("resize_disk")

    def apply_ipfilter(self, *a, **kw):
        return self._rec("apply_ipfilter")

    def start(self, vmid, vt="qemu"):
        return self._rec("start", vmid=vmid)

    def stop(self, vmid, vt="qemu"):
        return self._rec("stop", vmid=vmid)

    def delete(self, vmid, vt="qemu"):
        FakePx.existing.discard(vmid)
        return self._rec("delete", vmid=vmid)

    def set_peers(self, *a, **kw):
        return self._rec("set_peers")


class FakeStore:
    files: dict = {}
    fail_remove = False

    def put(self, name, content):
        FakeStore.files[name] = content

    def remove(self, name):
        if FakeStore.fail_remove:
            raise snippets.SnippetError("ssh down")
        FakeStore.files.pop(name, None)


@pytest.fixture()
def fakes(monkeypatch):
    import app.jobs.handlers as handlers

    FakePx.calls, FakePx.existing = [], set()
    FakeStore.files, FakeStore.fail_remove = {}, False
    monkeypatch.setattr(handlers, "ProxmoxClient", FakePx)
    monkeypatch.setattr(handlers, "SnippetStore", FakeStore)
    return handlers


def _cloudinit_calls():
    return [kw for n, kw in FakePx.calls if n == "set_cloudinit"]


def test_create_writes_snippet_and_cicustom(db, seeded, fakes):
    from app.models import SshKey

    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    db.add(SshKey(user_id=seeded["user"].id, name="k", public_key=KEYS))
    db.commit()
    out = service.create_server(db, seeded["user"], "ccjob", "wy-1-1", "ubuntu-24.04", user_data=GOOD)
    job = db.scalar(select(Job).where(Job.type == "instance.create"))
    fakes.instance_create(db, job)

    i = db.get(Instance, out["id"])
    name = f"wy-user-{i.vmid}.yml"
    assert set(FakeStore.files) == {name}
    doc = yaml.safe_load(FakeStore.files[name])
    assert FakeStore.files[name].startswith("#cloud-config\n")
    assert doc["hostname"] == "ccjob" and doc["ssh_authorized_keys"] == [KEYS] and doc["packages"] == ["git", "htop"]
    (ci,) = _cloudinit_calls()
    assert ci["cicustom"] == f"user=local:snippets/{name},vendor=local:snippets/wy-tls.yml"  # os image => TLS on
    assert ci["ipconfig0"].startswith("ip=10.66.0.")  # network still from PVE
    # snippet is on the node before the VM starts
    order = [n for n, _ in FakePx.calls]
    assert order.index("set_cloudinit") < order.index("start")


def test_create_without_user_data_keeps_legacy_cicustom(db, seeded, fakes):
    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    service.create_server(db, seeded["user"], "plainjob", "wy-1-1", "ubuntu-24.04", tls_passthrough=False)
    fakes.instance_create(db, db.scalar(select(Job).where(Job.type == "instance.create")))
    assert FakeStore.files == {}
    assert _cloudinit_calls()[0]["cicustom"] is None


def _provisioned(db, seeded, label, vmid, user_data):
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=seeded["image"].id,
        label=label,
        hostname=f"{label}.warpyard.test",
        vmid=vmid,
        tls_passthrough=False,
        user_data=user_data,
    )
    i.status = "running"
    db.add(i)
    db.flush()
    ip = db.scalar(select(IpAddress).where(IpAddress.instance_id.is_(None)))
    ip.instance_id = i.id
    ip.mac = "BC:24:11:00:00:02"
    db.commit()
    FakePx.existing.add(vmid)
    return i


def test_rebuild_reapplies_snippet(db, seeded, fakes):
    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    i = _provisioned(db, seeded, "rb", 90200, GOOD)
    job = Job(type="instance.rebuild", instance_id=i.id)
    db.add(job)
    db.commit()
    fakes.instance_rebuild(db, job)
    assert "wy-user-90200.yml" in FakeStore.files
    assert _cloudinit_calls()[0]["cicustom"] == "user=local:snippets/wy-user-90200.yml"  # TLS off => no vendor


def test_destroy_removes_snippet(db, seeded, fakes):
    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    i = _provisioned(db, seeded, "dz", 90201, GOOD)
    FakeStore.files["wy-user-90201.yml"] = "x"
    FakeStore.files["wy-user-90999.yml"] = "other tenant"
    job = Job(type="instance.destroy", instance_id=i.id)
    db.add(job)
    db.commit()
    fakes.instance_destroy(db, job)
    assert set(FakeStore.files) == {"wy-user-90999.yml"}
    assert i.status == "destroyed"


def test_destroy_snippet_failure_is_best_effort(db, seeded, fakes):
    from app.models import Event

    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    i = _provisioned(db, seeded, "dz2", 90202, GOOD)
    FakeStore.fail_remove = True
    job = Job(type="instance.destroy", instance_id=i.id)
    db.add(job)
    db.commit()
    fakes.instance_destroy(db, job)
    assert i.status == "destroyed"
    ev = db.scalar(select(Event).where(Event.instance_id == i.id, Event.action == "instance.destroy"))
    assert "ssh down" in ev.detail["snippet_cleanup"]


def test_destroy_without_user_data_never_touches_store(db, seeded, fakes):
    ipam.seed_pool(db, network="10.66.0.0", gateway="10.66.0.1", first=100, last=110)
    i = _provisioned(db, seeded, "dz3", 90203, None)
    FakeStore.fail_remove = True  # would blow up if called
    job = Job(type="instance.destroy", instance_id=i.id)
    db.add(job)
    db.commit()
    fakes.instance_destroy(db, job)
    assert i.status == "destroyed"


# ── SnippetStore (ssh subprocess) ────────────────────────────────────────────


def test_snippet_store_ssh_argv_and_errors(monkeypatch):
    runs = []

    class R:
        def __init__(self, rc, err=""):
            self.returncode, self.stderr = rc, err

    def fake_run(argv, **kw):
        runs.append((argv, kw))
        return R(0) if "wy-user-1.yml" in argv else R(1, "wy-snippet: bad name")

    monkeypatch.setattr(snippets.subprocess, "run", fake_run)
    monkeypatch.setattr(service.get_settings(), "SNIPPET_SSH_KEY", "/tmp/k")  # noqa: S108
    st = snippets.SnippetStore()
    st.put("wy-user-1.yml", "#cloud-config\n")
    argv, kw = runs[0]
    assert argv[0] == "ssh" and argv[1:3] == ["-i", "/tmp/k"] and "BatchMode=yes" in argv  # noqa: S108
    assert argv[-4:] == ["--", "wy-snippet", "put", "wy-user-1.yml"]
    assert kw["input"] == "#cloud-config\n" and kw["timeout"] == 30 and "shell" not in kw
    st.remove("wy-user-1.yml")
    assert runs[1][0][-3:] == ["wy-snippet", "rm", "wy-user-1.yml"] and runs[1][1]["input"] is None
    # names are pinned client-side too (never reach ssh)
    for bad in ("wy-tls.yml", "../wy-user-1.yml", "wy-user-1.yml; rm -rf /", "wy-user-x.yml"):
        with pytest.raises(snippets.SnippetError, match="refusing"):
            st.put(bad, "x")
    assert len(runs) == 2
    with pytest.raises(snippets.SnippetError, match="bad name"):
        st.remove("wy-user-2.yml")
