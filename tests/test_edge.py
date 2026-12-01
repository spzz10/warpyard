import os

from app.models import HttpRoute, Instance, IpAddress


def _live_instance_with_route(db, seeded, host="app.warpyard.test", ip="10.66.0.150"):
    inst = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="app")
    inst.status = "running"
    db.add(inst)
    db.flush()
    db.add(IpAddress(address=ip, gateway="10.66.0.1", instance_id=inst.id))
    db.add(HttpRoute(instance_id=inst.id, hostname=host, target_port=8080))
    db.commit()
    return inst


def test_edge_routes_requires_token(client, db, seeded):
    os.environ["EDGE_SYNC_TOKEN"] = ""
    from app.config import get_settings

    get_settings.cache_clear()
    _live_instance_with_route(db, seeded)
    # no token configured -> always 401
    assert client.get("/edge/routes").status_code == 401


def test_edge_routes_returns_live_routes(client, db, seeded):
    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    _live_instance_with_route(db, seeded)
    r = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["http"] == [
        {
            "hostname": "app.warpyard.test",
            "upstream": "10.66.0.150:8080",
            "passthrough": False,
            "gated": False,
            "https_upstream": "10.66.0.150:443",
            "proxy_protocol": False,
            "previews": False,
            "sleeping": False,
        }
    ]
    # wrong token rejected
    assert client.get("/edge/routes", headers={"Authorization": "Bearer nope"}).status_code == 401
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    get_settings.cache_clear()


def test_edge_routes_marks_sleeping(client, db, seeded):
    """An auto-slept server's routes carry sleeping=true so the agent renders the wake page
    instead of proxying to the powered-off VM; a user-stopped server does not."""
    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    inst = _live_instance_with_route(db, seeded)
    inst.status = "sleeping"
    db.commit()
    entry = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"}).json()["http"][0]
    assert entry["sleeping"] is True and entry["passthrough"] is False
    inst.status = "stopped"
    db.commit()
    entry = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"}).json()["http"][0]
    assert entry["sleeping"] is False
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    get_settings.cache_clear()


def test_edge_routes_marks_passthrough(client, db, seeded):
    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    inst = _live_instance_with_route(db, seeded)
    inst.tls_passthrough = True  # VM terminates its own TLS
    db.commit()
    r = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"})
    entry = r.json()["http"][0]
    assert entry["passthrough"] is True
    assert entry["https_upstream"] == "10.66.0.150:443"
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    get_settings.cache_clear()


def test_create_server_sets_tls_passthrough_for_web(db, seeded):
    """os/app images terminate their own TLS; game images stay edge-terminated."""
    from app import service
    from app.models import Image

    seeded["user"].max_instances = 10
    seeded["user"].max_vcpus = 100
    seeded["user"].max_disk_gb = 1000
    for slug, category in [("os-x", "os"), ("app-x", "app"), ("game-x", "game")]:
        db.add(Image(slug=slug, name=slug, distro="ubuntu", version="24.04", template_vmid=9000, category=category))
    db.commit()
    for slug, expected in [("os-x", True), ("app-x", True), ("game-x", False)]:
        out = service.create_server(db, seeded["user"], f"srv-{slug}", seeded["plan"].slug, slug)
        inst = db.get(service.Instance, out["id"])
        assert inst.tls_passthrough is expected, slug


def test_create_server_toggles(db, seeded):
    """tls_passthrough overrides the image default; encrypted is opt-in."""
    from app import service
    from app.models import Image

    seeded["user"].max_instances = 10
    seeded["user"].max_vcpus = 100
    seeded["user"].max_disk_gb = 1000
    db.add(Image(slug="webz", name="webz", distro="ubuntu", version="24.04", template_vmid=9000, category="app"))
    db.add(Image(slug="gamez", name="gamez", distro="ubuntu", version="24.04", template_vmid=9000, category="game"))
    db.commit()
    # explicit tls off on a web image + encrypted on
    a = db.get(
        service.Instance, service.create_server(db, seeded["user"], "a", seeded["plan"].slug, "webz", False, True)["id"]
    )
    assert a.tls_passthrough is False and a.encrypted is True
    # tls on for a game (override), encrypted defaults off
    b = db.get(
        service.Instance, service.create_server(db, seeded["user"], "b", seeded["plan"].slug, "gamez", True)["id"]
    )
    assert b.tls_passthrough is True and b.encrypted is False


def test_new_form_renders_toggles(client, db, seeded):
    from app import security

    seeded["user"].password_hash = security.hash_password("pw12345678")
    db.commit()
    client.post("/login", data={"email": seeded["user"].email, "password": "pw12345678"})
    r = client.get("/new")
    assert r.status_code == 200
    assert 'name="tls_e2e"' in r.text and 'name="encrypt"' in r.text
    assert "50 new certificates per week" in r.text


def test_edge_excludes_destroyed(client, db, seeded):
    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    inst = _live_instance_with_route(db, seeded)
    inst.status = "destroyed"
    db.commit()
    r = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"})
    assert r.json()["http"] == []
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    get_settings.cache_clear()


def test_edge_routes_previews_flag(client, db, seeded):
    """Only the system route of a previews-enabled server is marked previews."""
    import pytest as _pytest

    from app import service
    from app.models import Image

    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    web = Image(slug="web-2404", name="Web", distro="ubuntu", version="24.04", template_vmid=9032, category="app")
    db.add(web)
    db.flush()
    inst = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=web.id, label="site")
    inst.status = "running"
    inst.previews_enabled = True
    db.add(inst)
    db.flush()
    db.add(IpAddress(address="10.66.0.151", gateway="10.66.0.1", instance_id=inst.id))
    db.add(HttpRoute(instance_id=inst.id, hostname="site.warpyard.test", target_port=80, kind="system"))
    db.add(HttpRoute(instance_id=inst.id, hostname="example.com", target_port=80, kind="custom"))
    db.commit()
    body = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"}).json()
    flags = {r["hostname"]: r["previews"] for r in body["http"]}
    assert flags == {"site.warpyard.test": True, "example.com": False}
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    get_settings.cache_clear()

    # '--' in a server name is rejected (it's the preview hostname separator)
    with _pytest.raises(service.ServiceError, match="--"):
        service.create_server(db, seeded["user"], "my--site", seeded["plan"].slug, "web-2404")
    # deploy-image creates default previews on; gating a server turns them off + blocks re-enable
    out = service.create_server(db, seeded["user"], "fresh", seeded["plan"].slug, "web-2404")
    fresh = db.get(Instance, out["id"])
    assert fresh.previews_enabled is True
    fresh.status = "running"
    db.commit()
    service.set_gate(db, seeded["user"], fresh.id, True)
    assert fresh.previews_enabled is False
    with _pytest.raises(service.ServiceError, match="access protection"):
        service.set_previews(db, seeded["user"], fresh.id, True)


def test_edge_routes_proxy_protocol_flag(client, db, seeded):
    os.environ["EDGE_SYNC_TOKEN"] = "sekret"
    from app.config import get_settings

    get_settings.cache_clear()
    inst = _live_instance_with_route(db, seeded)
    inst.tls_passthrough = True
    db.commit()
    entry = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"}).json()["http"][0]
    assert entry["proxy_protocol"] is False  # off by default
    inst.proxy_protocol = True
    db.commit()
    entry = client.get("/edge/routes", headers={"Authorization": "Bearer sekret"}).json()["http"][0]
    assert entry["proxy_protocol"] is True
    os.environ.pop("EDGE_SYNC_TOKEN", None)
    get_settings.cache_clear()


def test_agent_render_l4_adds_proxy_protocol_only_when_flagged():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parent.parent / "edge" / "warpyard-edge-agent.py"
    spec = importlib.util.spec_from_file_location("wy_edge_agent_pp", path)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    route = {"hostname": "a.example.com", "https_upstream": "10.66.0.5:443"}
    m = agent.matcher_name("a.example.com")
    plain = agent.render_l4(route)
    assert plain == f"@{m} tls sni a.example.com\nroute @{m} {{\n\tproxy 10.66.0.5:443\n}}\n"
    assert "proxy_protocol" not in agent.render_l4({**route, "proxy_protocol": False})
    flagged = agent.render_l4({**route, "proxy_protocol": True})
    assert flagged == (
        f"@{m} tls sni a.example.com\nroute @{m} {{\n\tproxy {{\n"
        "\t\tproxy_protocol v2\n\t\tupstream 10.66.0.5:443\n\t}\n}\n"
    )


def _edge_agent(name):
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parent.parent / "edge" / "warpyard-edge-agent.py"
    spec = importlib.util.spec_from_file_location(name, path)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    return agent


def test_forward_units_udp_children_time_out_and_tcp_units_are_unchanged():
    """Issue #12: UDP relay children never exited (one per peer, for good). They get an idle
    timeout; a TCP unit's text must stay byte-identical, or the next sync restarts every TCP
    forward (SSH, Minecraft Java) for nothing."""
    agent = _edge_agent("wy_edge_agent_fwd")
    tcp = agent.forward_unit("tcp", 2380, "10.66.0.80:22")
    assert tcp == (
        "[Unit]\nDescription=Warpyard TCP forward 2380\nAfter=network.target\n\n"
        "[Service]\nExecStart=/usr/bin/socat TCP-LISTEN:2380,fork,reuseaddr TCP:10.66.0.80:22\n"
        "Restart=always\n\n[Install]\nWantedBy=multi-user.target\n"
    )
    udp = agent.forward_unit("udp", 40007, "10.66.0.121:25565")
    assert "ExecStart=/usr/bin/socat -T 300 UDP-LISTEN:40007,fork,reuseaddr UDP:10.66.0.121:25565\n" in udp
    # every forward retries a failed bind for good (one prefix drop-in), never gives up
    assert agent.DROPIN_DIR == "/etc/systemd/system/warpyard-fwd-.service.d"
    assert "StartLimitIntervalSec=0" in agent.DROPIN and "RestartSec=2" in agent.DROPIN
    assert agent.RESERVED_PORTS == "30000-49999"


def test_agent_matcher_names_never_collide_and_malformed_routes_are_refused():
    """2026-11-13 audit: a-b.x.tld and a.b.x.tld used to share one matcher name, which made
    Caddy reject the whole config. And the agent checks route shape itself (it runs as root)."""
    agent = _edge_agent("wy_edge_agent_matcher")
    pairs = [("a-b.x.tld", "a.b.x.tld"), ("foo-example.com", "foo.example.com")]
    for one, two in pairs:
        assert agent.matcher_name(one) != agent.matcher_name(two)
        assert agent.matcher_name(one) == agent.matcher_name(one)
    ok = {"hostname": "web.example.com", "upstream": "10.66.0.5:80"}
    assert agent.valid_route(ok)
    for bad in ("x.example.com\n.", "../etc/passwd", "a b.com", "UPPER.com", "nodot", "", None, "a.com {"):
        assert not agent.valid_route({**ok, "hostname": bad})
    assert not agent.valid_route({**ok, "upstream": "10.66.0.5:80\nrespond x"})
    assert not agent.valid_route({**ok, "https_upstream": "evil.example:443"})
