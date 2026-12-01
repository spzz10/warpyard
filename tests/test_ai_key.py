"""The AI-endpoint key: one LiteLLM virtual key per member, minted/rotated/revoked via the
service layer. The hub client is monkeypatched — no network in tests."""

import pytest

from app import aihub, security, service
from app.models import AiKey


@pytest.fixture()
def hub(monkeypatch):
    """Fake LiteLLM hub: records mints/revokes, mints deterministic keys."""
    state = {"minted": [], "revoked": [], "fail_mint": False}

    def mint_key(alias):
        if state["fail_mint"]:
            raise aihub.AiHubError("The AI hub is unreachable right now — try again later.")
        state["minted"].append(alias)
        return f"sk-test-{alias}"

    def revoke_key(key):
        state["revoked"].append(key)

    monkeypatch.setenv("AIHUB_MASTER_KEY", "sk-master")
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(aihub, "mint_key", mint_key)
    monkeypatch.setattr(aihub, "revoke_key", revoke_key)
    yield state
    get_settings.cache_clear()


def test_enable_is_idempotent(db, seeded, hub):
    user = seeded["user"]
    out = service.enable_ai_key(db, user)
    assert out["enabled"] and out["key"] == f"sk-test-wy-user-{user.id}-v1"
    again = service.enable_ai_key(db, user)
    assert again["key"] == out["key"]
    assert len(hub["minted"]) == 1
    assert db.query(AiKey).count() == 1


def test_rotate_mints_before_revoking(db, seeded, hub):
    user = seeded["user"]
    service.enable_ai_key(db, user)
    out = service.rotate_ai_key(db, user)
    assert out["key"].endswith("-v2")
    # old key revoked, new one live — and the mint happened under a fresh alias
    assert hub["revoked"] == [f"sk-test-wy-user-{user.id}-v1"]
    k = db.query(AiKey).one()
    assert k.alias_version == 2 and k.key_alias == f"wy-user-{user.id}-v2"


def test_rotate_failure_keeps_old_key(db, seeded, hub):
    user = seeded["user"]
    service.enable_ai_key(db, user)
    hub["fail_mint"] = True
    with pytest.raises(service.ServiceError) as e:
        service.rotate_ai_key(db, user)
    assert e.value.status == 503
    k = db.query(AiKey).one()
    assert k.alias_version == 1  # member is never left keyless
    assert hub["revoked"] == []


def test_disable_revokes_and_deletes(db, seeded, hub):
    user = seeded["user"]
    service.enable_ai_key(db, user)
    out = service.disable_ai_key(db, user)
    assert not out["enabled"]
    assert db.query(AiKey).count() == 0
    assert len(hub["revoked"]) == 1


def test_disabled_platform_hides_feature(db, seeded):
    # no master key configured -> available: False, enable raises a clear error
    out = service.get_ai_key(db, seeded["user"])
    assert out == {"enabled": False, "available": False}
    with pytest.raises(service.ServiceError):
        service.enable_ai_key(db, seeded["user"])


def test_account_page_card_and_rest(client, db, seeded, hub):
    user = seeded["user"]
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    client.post("/login", data={"email": user.email, "password": "pw12345678"})
    # enable through the web form, read it back on the page
    r = client.post("/account/ai-key", follow_redirects=False)
    assert r.status_code == 303 and "aierr" not in r.headers["location"]
    page = client.get("/account").text
    assert "Warpyard AI endpoint" in page and "sk-…" in page
