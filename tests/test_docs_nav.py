"""API reference navigation (uplift 06): every section is a link target, the "On this page"
list resolves, and MCP and the quick start come before the endpoint tables. The documented
paths themselves are not touched here. Also the request-invite page's "what happens next"."""

import re

from app import security


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


def test_every_section_has_an_anchor_and_the_list_resolves(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/docs").text
    sections = re.findall(r'<section class="wy-card" id="(api-[a-z-]+)"', html)
    assert len(sections) == 15 and len(set(sections)) == 15
    nav = html[html.index('class="wy-docs-toc"') : html.index('<div class="wy-docs">')]
    assert re.findall(r'href="#(api-[a-z-]+)"', nav) == sections  # same order as the page
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))


def test_mcp_and_quick_start_come_before_the_endpoint_tables(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/docs").text
    order = [html.index(f'id="api-{s}"') for s in ("basics", "quick-start", "mcp", "account", "servers")]
    assert order == sorted(order)
    # the contract is still documented where it was
    for path in ("/servers", "/servers/{id}/actions/{action}", "/account/ssh-keys", "/servers/{id}/snapshots"):
        assert path in html


def test_request_invite_says_what_happens_next(client):
    html = client.get("/request-invite").text
    assert "What happens next" in html and html.count("<li><b>") == 3
    assert html.index('action="/request-invite"') < html.index("What happens next")
    for banned in ("community", "friends", "other members"):
        assert banned not in html.lower()
