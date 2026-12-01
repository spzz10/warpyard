"""OAuth hardening (2026-11-13 audit): redirect URIs are validated at registration, the
authorize endpoint never redirects an anonymous visitor to a client, the consent page names
where approval goes, access tokens are stored hashed, and they can be revoked (from the
account page and by a password change)."""

import base64
import hashlib

import pytest
from sqlalchemy import select

from app import oauth, security
from app.models import OAuthToken

PW = "pw12345678"
VERIFIER = "v" * 48
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def _login(client, db, user):
    user.password_hash = security.hash_password(PW)
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": PW}, follow_redirects=False).status_code == 303


def _register(client, uri="https://client.example/cb", name="Test App"):
    r = client.post("/oauth/register", json={"client_name": name, "redirect_uris": [uri]})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _token(client, db, user, uri="https://client.example/cb"):
    cid = _register(client, uri)
    r = client.post(
        "/oauth/authorize",
        data={"client_id": cid, "redirect_uri": uri, "code_challenge": CHALLENGE, "state": "s", "decision": "approve"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    code = r.headers["location"].split("code=")[1].split("&")[0]
    r = client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER, "client_id": cid},
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


@pytest.mark.parametrize(
    "uri",
    [
        "javascript://localhost/%0aalert(1)",
        "data:text/html,x",
        "http://evil.example/cb",
        "file:///etc/passwd",
        "https://",
        "https://ok.example/cb#frag",
        "https://ok.example/cb\nhttps://evil.example/",
        "",
        123,
        "ftp://x.example/",
    ],
)
def test_register_rejects_unsafe_redirect_uris(client, uri):
    r = client.post("/oauth/register", json={"redirect_uris": [uri]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "http://localhost:3118/callback",
        "http://127.0.0.1:1/cb",
        "cursor://anysphere.cursor-retrieval/oauth/callback",
    ],
)
def test_register_accepts_real_client_redirects(client, uri):
    assert client.post("/oauth/register", json={"redirect_uris": [uri]}).status_code == 201


def test_register_caps_the_uri_count_and_ignores_a_non_string_name(client):
    many = [f"https://c{i}.example/cb" for i in range(oauth.MAX_REDIRECT_URIS + 1)]
    assert client.post("/oauth/register", json={"redirect_uris": many}).status_code == 400
    assert client.post("/oauth/register", json={"client_name": {"a": 1}, "redirect_uris": many[:1]}).status_code == 201


def test_authorize_never_redirects_an_anonymous_visitor_to_the_client(client):
    cid = _register(client, "https://evil.example/landing")
    r = client.get(
        f"/oauth/authorize?client_id={cid}&redirect_uri=https://evil.example/landing", follow_redirects=False
    )
    assert r.status_code == 400 and "location" not in r.headers


def test_consent_names_the_destination(client, db, seeded):
    _login(client, db, seeded["user"])
    cid = _register(client, "https://client.example/cb", name="Claude")
    r = client.get(
        f"/oauth/authorize?client_id={cid}&redirect_uri=https://client.example/cb"
        f"&response_type=code&code_challenge_method=S256&code_challenge={CHALLENGE}"
    )
    assert r.status_code == 200 and "client.example" in r.text


def test_token_is_stored_hashed_and_still_validates(client, db, seeded):
    user = seeded["user"]
    _login(client, db, user)
    access = _token(client, db, user)
    stored = db.scalars(select(OAuthToken.token)).all()
    assert stored == [hashlib.sha256(access.encode()).hexdigest()] and access not in stored
    assert oauth.user_for_token(db, access).id == user.id
    assert oauth.user_for_token(db, stored[0]) is None  # the hash itself is not a credential


def test_token_exchange_rejects_a_different_redirect_uri(client, db, seeded):
    _login(client, db, seeded["user"])
    uri = "https://client.example/cb"
    cid = _register(client, uri)
    r = client.post(
        "/oauth/authorize",
        data={"client_id": cid, "redirect_uri": uri, "code_challenge": CHALLENGE, "decision": "approve"},
        follow_redirects=False,
    )
    code = r.headers["location"].split("code=")[1].split("&")[0]
    r = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "client_id": cid,
            "redirect_uri": "https://other.example/cb",
        },
    )
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_connected_app_is_listed_and_revocable_by_its_owner_only(client, db, seeded):
    user = seeded["user"]
    _login(client, db, user)
    access = _token(client, db, user)
    page = client.get("/account")
    assert page.status_code == 200 and "Connected apps" in page.text and "Test App" in page.text
    tok_id = db.scalar(select(OAuthToken.id))
    # another account cannot revoke it
    from app.models import User

    other = User(email="other@example.com")
    db.add(other)
    db.commit()
    assert oauth.revoke_app(db, other, tok_id) is False
    assert oauth.user_for_token(db, access) is not None
    r = client.post(f"/account/apps/{tok_id}/revoke", follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert oauth.user_for_token(db, access) is None


def test_password_change_revokes_connected_apps(client, db, seeded):
    user = seeded["user"]
    _login(client, db, user)
    access = _token(client, db, user)
    r = client.post("/account/password", data={"current": PW, "new": "a-new-passphrase", "confirm": "a-new-passphrase"})
    assert r.status_code in (200, 303), r.text
    db.expire_all()
    assert oauth.user_for_token(db, access) is None
