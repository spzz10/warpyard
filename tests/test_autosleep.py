"""Auto-sleep (scale-to-zero): the sleeping state, the idle evaluator on synthetic rrd data,
the sleep/wake handlers, the edge payload + agent rendering, the public wake endpoint, and
the API / MCP / web surfaces."""

import importlib.util
import os
import pathlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

import app.jobs.handlers as handlers
from app import autosleep, gamequery, mailer, poppaping, ratelimit, service, states, vmstats
from app.api_auth import generate_key
from app.models import ApiKey, EdgeMapping, Event, HttpRoute, Image, Instance, IpAddress, Job

NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)
AGENT_PATH = pathlib.Path(__file__).resolve().parent.parent / "edge" / "warpyard-edge-agent.py"


def _agent():
    spec = importlib.util.spec_from_file_location("wy_edge_agent", AGENT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _points(days: float, *, net=100.0, cpu=1.0, first_live_offset=0.0, gap_every=0, step=1800) -> list[dict]:
    """Synthetic shaped rrd points (vmstats.points shape) covering the last `days` up to NOW.
    net = bytes/sec split over in/out, cpu = %. Points before first_live_offset days (from the
    window start) are gaps; every gap_every-th point is a gap too."""
    out = []
    start = NOW.timestamp() - days * 86400
    live_from = start + first_live_offset * 86400
    n = int(days * 86400 / step)
    for k in range(n + 1):
        t = int(start + k * step)
        gap = t < live_from or (gap_every and k % gap_every == 0)
        out.append(
            {
                "t": t,
                "cpu": None if gap else cpu,
                "mem": None,
                "maxmem": None,
                "netin": None if gap else net / 2,
                "netout": None if gap else net / 2,
                "diskread": None,
                "diskwrite": None,
            }
        )
    return out


def _inst(db, seeded, *, status="running", days=3, age_days=10, label="idle1", vmid=90071, image=None, **kw):
    i = Instance(
        user_id=seeded["user"].id,
        plan_id=seeded["plan"].id,
        image_id=(image or seeded["image"]).id,
        label=label,
        hostname=f"{label}.warpyard.test",
        vmid=vmid,
        autosleep_days=days,
        created_at=NOW - timedelta(days=age_days),
        **kw,
    )
    i.status = status
    db.add(i)
    db.flush()
    db.add(IpAddress(address=f"10.66.0.{vmid % 200 + 20}", gateway="10.66.0.1", instance_id=i.id))
    db.add(HttpRoute(instance_id=i.id, hostname=i.hostname, target_port=80))
    db.commit()
    return i


@pytest.fixture()
def frozen(monkeypatch):
    monkeypatch.setattr(autosleep, "utcnow", lambda: NOW)


@pytest.fixture()
def quiet(monkeypatch):
    calls = []

    def fake_points(vmid, timeframe, virt="qemu"):
        calls.append((vmid, timeframe, virt))
        return _points(31)

    monkeypatch.setattr(vmstats, "points", fake_points)
    return calls


class FakePx:
    statuses: dict = {}
    calls: list = []

    def __init__(self, role="power"):
        self.role = role

    def vm_status(self, vmid, vt="qemu"):
        return {"status": FakePx.statuses.get(vmid, "stopped")}

    def start(self, vmid, vt="qemu"):
        FakePx.calls.append(("start", vmid))
        FakePx.statuses[vmid] = "running"

    def shutdown(self, vmid, vt="qemu"):
        FakePx.calls.append(("shutdown", vmid))
        FakePx.statuses[vmid] = "stopped"

    def pool_vmids(self):
        return set(FakePx.statuses)


@pytest.fixture()
def px(monkeypatch):
    FakePx.statuses, FakePx.calls = {}, []
    monkeypatch.setattr(handlers, "ProxmoxClient", FakePx)
    return FakePx


@pytest.fixture()
def mails(monkeypatch):
    out = []
    monkeypatch.setattr(mailer, "send_server_alert", lambda to, label, host, kind, **kw: out.append((to, kind)) or True)
    return out


@pytest.fixture()
def monitor_calls(monkeypatch):
    out = []
    monkeypatch.setattr(poppaping, "pause_monitor", lambda k, m: out.append("pause"))
    monkeypatch.setattr(poppaping, "resume_monitor", lambda k, m: out.append("resume"))
    return out


def _jobs(db, type_):
    return db.scalars(select(Job).where(Job.type == type_)).all()


# ── state machine ──────────────────────────────────────────────────────────────
def _make(status):
    i = Instance(user_id=1, plan_id=1, image_id=1, label="x")
    i.status = status
    return i


def test_sleep_path_goes_through_stopping_only():
    i = _make(states.RUNNING)
    with pytest.raises(states.InvalidTransition):
        states.transition(i, states.SLEEPING)  # never a direct jump: the power path owns it
    states.transition(i, states.STOPPING)
    states.transition(i, states.SLEEPING)
    assert i.status == states.SLEEPING
    j = _make(states.STOPPED)
    with pytest.raises(states.InvalidTransition):
        states.transition(j, states.SLEEPING)  # a user-stopped server is never "asleep"


def test_sleeping_exits_like_stopped():
    for target in (states.STARTING, states.REBUILDING, states.RESIZING, states.RESTORING, states.DESTROYING):
        i = _make(states.SLEEPING)
        states.transition(i, target)
    i = _make(states.SLEEPING)
    states.transition(i, states.STARTING)
    states.transition(i, states.BOOTING)
    states.transition(i, states.RUNNING)
    assert states.ERROR in states.TRANSITIONS[states.SLEEPING]
    assert states.SLEEPING in states.ALL_STATES and states.SLEEPING not in states.TERMINAL_STATES


def test_verb_gating_for_sleep_and_wake():
    assert states.can_enqueue("instance.sleep", states.RUNNING)
    assert not states.can_enqueue("instance.sleep", states.STOPPED)
    assert states.can_enqueue("instance.wake", states.SLEEPING)
    assert not states.can_enqueue("instance.wake", states.STOPPED)  # only auto-slept servers wake
    assert states.can_enqueue("instance.start", states.SLEEPING)
    for verb in ("instance.rebuild", "instance.destroy", "instance.resize", "instance.backup", "instance.rollback"):
        assert states.can_enqueue(verb, states.SLEEPING), verb
    assert not states.can_enqueue("instance.stop", states.SLEEPING)  # already off


# ── idle evaluator ─────────────────────────────────────────────────────────────
def test_idle_stats_quiet_window():
    st = autosleep.idle_stats(_points(3, net=300.0, cpu=2.5), 3, NOW)
    assert st["avg_net_bps"] == 300.0 and st["max_cpu_pct"] == 2.5 and st["gaps"] == 0
    assert st["samples"] == 3 * 48 + 1


def test_idle_stats_ignores_points_outside_window():
    pts = _points(7, net=1e6, cpu=90.0)  # a busy earlier week...
    recent = _points(2, net=10.0, cpu=1.0)  # ...then two quiet days
    merged = [p for p in pts if p["t"] < recent[0]["t"]] + recent
    st = autosleep.idle_stats(merged, 2, NOW)
    assert st["avg_net_bps"] == 10.0 and st["max_cpu_pct"] == 1.0


def test_idle_stats_needs_full_coverage():
    assert autosleep.idle_stats([], 3, NOW) is None
    assert autosleep.idle_stats(_points(3, first_live_offset=2.0), 3, NOW) is None  # woken 1 day ago
    assert autosleep.idle_stats(_points(3, gap_every=4), 3, NOW) is None  # 25% gaps
    assert autosleep.idle_stats(_points(3, gap_every=20), 3, NOW) is not None  # a few reboots are fine
    assert autosleep.idle_stats(_points(3, first_live_offset=0.05), 3, NOW) is not None  # within slack


def test_is_idle_thresholds_and_timeframe(db, seeded, monkeypatch):
    seen = []

    def fake(vmid, timeframe, virt="qemu"):
        seen.append(timeframe)
        return fake.data

    monkeypatch.setattr(vmstats, "points", fake)
    i = _inst(db, seeded, days=3)
    fake.data = _points(3, net=500.0, cpu=3.0)
    assert autosleep.is_idle(i, NOW) == (True, {"avg_net_bps": 500.0, "max_cpu_pct": 3.0, "samples": 145, "gaps": 0})
    fake.data = _points(3, net=50_000.0, cpu=3.0)  # steady traffic
    assert autosleep.is_idle(i, NOW)[0] is False
    fake.data = _points(3, net=100.0, cpu=1.0)
    fake.data[-5]["cpu"] = 40.0  # one busy half hour
    assert autosleep.is_idle(i, NOW)[0] is False
    assert seen == ["week"] * 3
    i.autosleep_days = 14
    fake.data = _points(14)
    assert autosleep.is_idle(i, NOW)[0] is True
    assert seen[-1] == "month"


# ── the sweep ──────────────────────────────────────────────────────────────────
def test_sweep_sleeps_idle_server_once(db, seeded, frozen, quiet):
    i = _inst(db, seeded)
    assert autosleep.schedule_due_sleeps(db) == 1
    jobs = _jobs(db, "instance.sleep")
    assert len(jobs) == 1 and jobs[0].instance_id == i.id
    ev = db.scalar(select(Event).where(Event.action == "instance.autosleep"))
    assert ev.detail["days"] == 3 and ev.detail["avg_net_bps"] == 100.0
    assert quiet == [(i.vmid, "week", "qemu")]
    assert autosleep.schedule_due_sleeps(db) == 0  # the queued job now owns it


def test_sweep_skips_young_disabled_stopped_and_busy(db, seeded, frozen, quiet):
    _inst(db, seeded, label="young", vmid=90072, age_days=2)  # younger than its 3-day window
    _inst(db, seeded, label="off", vmid=90073, days=0)
    _inst(db, seeded, label="stopped", vmid=90074, status="stopped")
    busy = _inst(db, seeded, label="busy", vmid=90075)
    db.add(Job(type="instance.backup", instance_id=busy.id))
    db.commit()
    assert autosleep.schedule_due_sleeps(db) == 0
    assert quiet == []  # no rrd reads for servers that can't sleep anyway


def test_sweep_never_sleeps_occupied_game_server(db, seeded, frozen, quiet, monkeypatch):
    game = Image(
        slug="minecraft",
        name="MC",
        distro="ubuntu",
        version="24.04",
        template_vmid=9003,
        category="game",
        ports="tcp:25565",
    )
    db.add(game)
    db.flush()
    i = _inst(db, seeded, label="mc", vmid=90076, image=game)
    db.add(EdgeMapping(instance_id=i.id, protocol="tcp", public_port=30300, target_port=25565))
    db.commit()
    monkeypatch.setattr(gamequery, "players_for_slug", lambda slug, host, port: {"online": 2, "max": 20})
    assert autosleep.schedule_due_sleeps(db) == 0
    monkeypatch.setattr(gamequery, "players_for_slug", lambda slug, host, port: {"online": 0, "max": 20})
    assert autosleep.schedule_due_sleeps(db) == 1


def test_sweep_survives_metrics_failure(db, seeded, frozen, monkeypatch):
    from app.proxmox import ProxmoxError

    def boom(vmid, timeframe, virt="qemu"):
        raise ProxmoxError("rrd down")

    monkeypatch.setattr(vmstats, "points", boom)
    _inst(db, seeded)
    assert autosleep.schedule_due_sleeps(db) == 0


# ── handlers ───────────────────────────────────────────────────────────────────
def _monitored(db, seeded, **kw):
    seeded["user"].poppaping_api_key = "pp_k"
    return _inst(db, seeded, poppaping_monitor_id="mon-9", **kw)


def test_sleep_handler_lands_in_sleeping(db, seeded, px, mails, monitor_calls):
    i = _monitored(db, seeded)
    px.statuses[i.vmid] = "running"
    handlers.HANDLERS["instance.sleep"](db, Job(type="instance.sleep", instance_id=i.id))
    assert i.status == states.SLEEPING and i.slept_at is not None
    assert px.calls == [("shutdown", i.vmid)]
    assert monitor_calls == ["pause"]
    assert mails == [(seeded["user"].email, "sleeping")]
    assert db.scalar(select(Event).where(Event.action == "instance.sleep")).status == "succeeded"


def test_wake_handler_is_readiness_gated(db, seeded, px, monitor_calls, monkeypatch):
    i = _monitored(db, seeded, status="sleeping", slept_at=NOW)
    handlers.HANDLERS["instance.wake"](db, Job(type="instance.wake", instance_id=i.id))
    assert i.status == states.BOOTING and px.calls == [("start", i.vmid)]
    assert i.slept_at is not None  # still "waking" for the edge until the OS answers
    assert autosleep.waking(i)
    assert len(_jobs(db, "instance.await_ready")) == 1
    # a retry after the hand-off is a no-op (idempotent)
    handlers.HANDLERS["instance.wake"](db, Job(type="instance.wake", instance_id=i.id))
    assert px.calls == [("start", i.vmid)] and len(_jobs(db, "instance.await_ready")) == 1
    monkeypatch.setattr(handlers, "_port_open", lambda ip, port: True)
    handlers.instance_await_ready(db, Job(type="instance.await_ready", instance_id=i.id, payload={}))
    assert i.status == states.RUNNING and i.slept_at is None
    assert monitor_calls == ["resume"]
    assert not autosleep.waking(i)


def test_user_start_from_sleeping_clears_slept_at(db, seeded, px, monitor_calls):
    i = _monitored(db, seeded, status="sleeping", slept_at=NOW)
    handlers.HANDLERS["instance.start"](db, Job(type="instance.start", instance_id=i.id))
    assert i.status == states.RUNNING and i.slept_at is None and monitor_calls == ["resume"]


def test_reconciler_treats_sleeping_as_powered_off(db, seeded, px):
    from app import reconciler

    asleep = _inst(db, seeded, status="sleeping", slept_at=NOW)
    poked = _inst(db, seeded, label="poked", vmid=90077, status="sleeping", slept_at=NOW)
    px.statuses[asleep.vmid] = "stopped"
    px.statuses[poked.vmid] = "running"  # someone started it on the hypervisor
    findings = reconciler.reconcile(db, px("config"))
    assert asleep.status == states.SLEEPING and asleep.slept_at is not None
    assert poked.status == states.RUNNING and poked.slept_at is None
    assert [f["instance_id"] for f in findings if f["kind"] == "power-drift-repaired"] == [poked.id]


# ── edge payload + agent rendering ─────────────────────────────────────────────
def _edge_token():
    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    return {"Authorization": "Bearer sekret"}


def _clear_edge_token():
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    from app.config import get_settings

    get_settings.cache_clear()


def test_edge_routes_flag_sleeping_and_waking(client, db, seeded):
    hdr = _edge_token()
    try:
        a = _inst(db, seeded, label="a", vmid=90081, status="sleeping", slept_at=NOW)
        b = _inst(db, seeded, label="b", vmid=90082, status="starting", slept_at=NOW)  # mid-wake
        c = _inst(db, seeded, label="c", vmid=90083, status="stopped")  # user-stopped: never wakes
        d = _inst(db, seeded, label="d", vmid=90084, status="starting")  # plain user start
        flags = {r["hostname"]: r["sleeping"] for r in client.get("/edge/routes", headers=hdr).json()["http"]}
        assert flags == {a.hostname: True, b.hostname: True, c.hostname: False, d.hostname: False}
    finally:
        _clear_edge_token()


def test_agent_renders_wake_snippet():
    mod = _agent()
    snip = mod.render_wake_snippet({"hostname": "site.warpyard.test", "upstream": "10.66.0.5:80", "sleeping": True})
    name = mod.matcher_name("site.warpyard.test")
    assert snip.startswith(f"@{name} host site.warpyard.test\n")  # authorizer parses this line
    assert "rewrite * /edge/wake" in snip and f"reverse_proxy {mod.CP_PROXY}" in snip
    assert "header_up X-Wy-Host {host}" in snip
    assert "10.66.0.5:80" not in snip  # never proxies to the (off) VM
    assert "rewrite * /fav/site.png" in snip
    gated = mod.render_wake_snippet({"hostname": "priv.warpyard.test", "upstream": "10.66.0.6:80", "gated": True})
    assert "forward_auth" in gated and "uri /edge/gate" in gated and "rewrite * /edge/wake" in gated
    assert gated.index("forward_auth") < gated.index("rewrite * /edge/wake")  # members only
    prev = mod.render_preview({"hostname": "site.warpyard.test", "upstream": "10.66.0.5:80", "sleeping": True})
    assert prev.startswith("# wy-preview site.warpyard.test 10.66.0.5:80\n") and "rewrite * /edge/wake" in prev


def test_agent_sync_moves_sleeping_passthrough_host_to_terminator(tmp_path, monkeypatch):
    mod = _agent()
    monkeypatch.setattr(mod, "ROUTES_DIR", str(tmp_path / "routes.d"))
    monkeypatch.setattr(mod, "L4_DIR", str(tmp_path / "layer4.d"))
    route = {
        "hostname": "e2e.warpyard.test",
        "upstream": "10.66.0.7:80",
        "passthrough": True,
        "gated": False,
        "https_upstream": "10.66.0.7:443",
        "previews": False,
        "sleeping": False,
    }
    assert mod.sync({"http": [route]}) is True
    assert (tmp_path / "layer4.d" / "e2e.warpyard.test.l4").exists()
    assert not (tmp_path / "routes.d" / "e2e.warpyard.test.caddy").exists()
    # asleep: the edge must terminate TLS itself and show the wake page
    assert mod.sync({"http": [{**route, "sleeping": True}]}) is True
    assert not (tmp_path / "layer4.d" / "e2e.warpyard.test.l4").exists()
    body = (tmp_path / "routes.d" / "e2e.warpyard.test.caddy").read_text()
    assert "rewrite * /edge/wake" in body
    # awake again: back to passthrough, wake snippet gone
    assert mod.sync({"http": [route]}) is True
    assert (tmp_path / "layer4.d" / "e2e.warpyard.test.l4").exists()
    assert not (tmp_path / "routes.d" / "e2e.warpyard.test.caddy").exists()
    assert mod.sync({"http": [route]}) is False  # steady state: nothing to reload


# ── the public wake endpoint ───────────────────────────────────────────────────
def test_wake_endpoint_happy_path_is_idempotent(client, db, seeded):
    i = _inst(db, seeded, status="sleeping", slept_at=NOW)
    r = client.get("/edge/wake", headers={"X-Wy-Host": i.hostname})
    assert r.status_code == 503 and r.headers["retry-after"] == "6"
    assert '<meta http-equiv="refresh" content="6">' in r.text and "Waking up idle1.warpyard.test" in r.text
    assert len(_jobs(db, "instance.wake")) == 1
    assert db.scalar(select(Event).where(Event.action == "instance.wake")).detail == {"via": "visit"}
    # the browser refreshes every 6s: still the wake page, still one job
    r = client.get("/edge/wake", headers={"X-Wy-Host": i.hostname.upper()})
    assert r.status_code == 503 and len(_jobs(db, "instance.wake")) == 1
    # a branch-preview hostname wakes its parent
    r = client.get("/edge/wake", headers={"X-Wy-Host": f"feature--{i.hostname}"})
    assert r.status_code == 503 and len(_jobs(db, "instance.wake")) == 1
    # the worker picked it up: still "waking" until running
    i.status = "booting"
    db.commit()
    r = client.get("/edge/wake", headers={"X-Wy-Host": i.hostname})
    assert r.status_code == 503 and "Waking up" in r.text


def test_wake_endpoint_unknown_and_awake_hosts(client, db, seeded):
    r = client.get("/edge/wake", headers={"X-Wy-Host": "nobody.warpyard.test"})
    assert r.status_code == 404 and not _jobs(db, "instance.wake")
    assert client.get("/edge/wake").status_code == 404  # no host at all
    i = _inst(db, seeded)  # running: the edge is just a poll behind
    r = client.get("/edge/wake", headers={"X-Wy-Host": i.hostname})
    assert r.status_code == 200 and 'content="3"' in r.text and not _jobs(db, "instance.wake")
    off = _inst(db, seeded, label="off", vmid=90085, status="stopped")  # user-stopped: never woken
    r = client.get("/edge/wake", headers={"X-Wy-Host": off.hostname})
    assert r.status_code == 200 and not _jobs(db, "instance.wake") and off.status == "stopped"


def test_wake_endpoint_rate_limited(client, db, seeded, monkeypatch):
    monkeypatch.setitem(ratelimit.LIMITS, "wake", 2)
    i = _inst(db, seeded, status="sleeping", slept_at=NOW)
    for _ in range(2):
        assert client.get("/edge/wake", headers={"X-Wy-Host": i.hostname}).status_code == 503
    r = client.get("/edge/wake", headers={"X-Wy-Host": i.hostname})
    assert r.status_code == 429 and r.headers["retry-after"] == "60"
    # another client isn't affected
    r = client.get("/edge/wake", headers={"X-Wy-Host": i.hostname, "X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 503


def test_wake_endpoint_not_reachable_through_the_app_vhost_contract(client):
    # the edge Caddyfile blocks /edge* on the app vhost — this route lives under the same
    # prefix as /edge/gate so that contract keeps covering it
    from app.routes.edge import router

    assert any(r.path == "/edge/wake" for r in router.routes)


# ── service / API / MCP / web surfaces ─────────────────────────────────────────
def test_set_autosleep_validates_and_reports(db, seeded):
    i = _inst(db, seeded, days=0)
    out = service.set_autosleep(db, seeded["user"], i.id, 7)
    assert out["autosleep"] == {"enabled": True, "days": 7, "slept_at": None}
    for bad in (31, -1, "x", 0.5):
        with pytest.raises(service.ServiceError) as e:
            service.set_autosleep(db, seeded["user"], i.id, bad)
        assert e.value.status == 422
    assert service.set_autosleep(db, seeded["user"], i.id, "0")["autosleep"]["enabled"] is False
    i.slept_at = NOW
    i.autosleep_days = 3
    db.commit()
    j = service.server_json(i)
    assert j["autosleep"]["enabled"] is True and j["autosleep"]["days"] == 3
    assert j["autosleep"]["slept_at"].startswith("2026-09-02T12:00:00")  # sqlite round-trips naive
    assert db.scalar(select(Event).where(Event.action == "instance.autosleep_set")) is not None


@pytest.fixture()
def api_hdr(db, seeded):
    full, prefix, key_hash = generate_key()
    db.add(ApiKey(user_id=seeded["user"].id, name="t", prefix=prefix, key_hash=key_hash))
    db.commit()
    return {"Authorization": f"Bearer {full}"}


def test_rest_autosleep(client, db, seeded, api_hdr):
    i = _inst(db, seeded, days=0)
    r = client.put(f"/api/v1/servers/{i.id}/autosleep", json={"days": 5}, headers=api_hdr)
    assert r.status_code == 200 and r.json()["autosleep"] == {"enabled": True, "days": 5, "slept_at": None}
    assert client.put(f"/api/v1/servers/{i.id}/autosleep", json={"days": 99}, headers=api_hdr).status_code == 422
    assert client.get(f"/api/v1/servers/{i.id}", headers=api_hdr).json()["autosleep"]["days"] == 5
    assert client.get("/api/v1/servers", headers=api_hdr).json()[0]["autosleep"]["enabled"] is True
    assert client.put("/api/v1/servers/999/autosleep", json={"days": 1}, headers=api_hdr).status_code == 404


def test_mcp_set_autosleep_tool(db, seeded, monkeypatch):
    from app import mcp_server
    from app.database import SessionLocal  # the db fixture rebinds this to the test engine

    class Tok:
        subject = str(seeded["user"].id)

    monkeypatch.setattr(mcp_server, "get_access_token", lambda: Tok())
    monkeypatch.setattr(mcp_server, "SessionLocal", SessionLocal)
    i = _inst(db, seeded, days=0)
    out = mcp_server.set_autosleep(i.id, 2)
    assert out["autosleep"]["days"] == 2
    assert "error" in mcp_server.set_autosleep(i.id, 40)
    assert mcp_server.get_server(i.id)["autosleep"]["enabled"] is True


def _login(client, db, user):
    from app import security

    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


def test_web_autosleep_toggle_and_banner(client, db, seeded):
    i = _inst(db, seeded, days=0)
    _login(client, db, seeded["user"])
    r = client.post(f"/servers/{i.id}/autosleep", data={"enabled": "on", "days": "5"}, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(i)
    assert i.autosleep_days == 5
    html = client.get(f"/servers/{i.id}").text
    assert 'id="autosleep-form"' in html and '<option value="5" selected>' in html
    assert "sleep-banner" in html and "Sleeping</b>" not in html  # awake: empty banner slot
    client.post(f"/servers/{i.id}/autosleep", data={"days": "5"})  # switch off keeps nothing on
    db.refresh(i)
    assert i.autosleep_days == 0
    # asleep: banner + Wake button on the page, the poll fragment and the dashboard card
    i.status = "sleeping"
    i.slept_at = NOW
    db.commit()
    html = client.get(f"/servers/{i.id}").text
    assert "wakes on the first visit" in html and "Wake now" in html and "Sep 2, 12:00" in html
    frag = client.get(f"/servers/{i.id}/controls").text
    # the OOB status badge carries the sleeping state: the moon icon and the Sleeping label
    assert ">Wake<" in frag and 'id="sleep-banner" hx-swap-oob="true"' in frag
    assert 'id="status-chip" hx-swap-oob="true"' in frag and "#moon" in frag and "Sleeping</span>" in frag
    cards = client.get("/servers/cards").text
    assert "Sleeping" in cards and ">Wake<" in cards and f'href="https://{i.hostname}"' in cards
    # the Wake button maps to start
    r = client.post(f"/servers/{i.id}/start")
    assert r.status_code == 200 and len(_jobs(db, "instance.start")) == 1


def test_web_autosleep_owner_only(client, db, seeded):
    from app.models import User

    buddy = User(email="buddy9@example.com")
    db.add(buddy)
    db.commit()
    i = Instance(user_id=buddy.id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="theirs", vmid=90099)
    i.status = "running"
    db.add(i)
    db.commit()
    _login(client, db, seeded["user"])
    client.post(f"/servers/{i.id}/autosleep", data={"enabled": "on", "days": "3"})
    db.refresh(i)
    assert i.autosleep_days == 0
