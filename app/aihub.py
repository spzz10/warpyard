"""Thin LiteLLM admin client for the shared AI endpoint (gpu.example.com).

The control plane mints one virtual key per member against the LiteLLM proxy on the
GPU host and stores it (members retrieve it from their Account page; key material is
not retrievable from LiteLLM after minting). Tenants call the PUBLIC /v1 endpoint —
LiteLLM's admin surface is LAN-only and only the control plane talks to it.

⛔ Every key is minted with an explicit `models` allowlist — never a wildcard. That
plus the router's own model_list is the two-layer lockdown that keeps requests for
models we don't run rejected (see the gpu runbook)."""

import httpx

from app.config import get_settings

TIMEOUT = 10.0


class AiHubError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def enabled() -> bool:
    return bool(get_settings().AIHUB_MASTER_KEY)


def _request(method: str, path: str, **kwargs) -> httpx.Response:
    s = get_settings()
    try:
        r = httpx.request(
            method,
            f"{s.AIHUB_URL.rstrip('/')}{path}",
            headers={"Authorization": f"Bearer {s.AIHUB_MASTER_KEY}"},
            timeout=TIMEOUT,
            **kwargs,
        )
    except httpx.HTTPError as e:
        raise AiHubError(f"The AI hub is unreachable right now ({e.__class__.__name__}) — try again later.") from e
    return r


def mint_key(alias: str) -> str:
    """Mint a virtual key. Raises AiHubError with a user-showable message."""
    s = get_settings()
    r = _request(
        "POST",
        "/key/generate",
        json={
            "key_alias": alias,
            "models": s.aihub_models(),  # explicit allowlist — the lockdown invariant
            "rpm_limit": s.AIHUB_RPM_LIMIT,
            "max_parallel_requests": s.AIHUB_MAX_PARALLEL,
        },
    )
    if r.status_code >= 400:
        raise AiHubError(f"AI hub key mint failed: {r.text[:200]}")
    key = (r.json() or {}).get("key")
    if not key:
        raise AiHubError("AI hub returned no key.")
    return str(key)


def revoke_key(key: str) -> None:
    """Best-effort revoke — a key already gone is success."""
    r = _request("POST", "/key/delete", json={"keys": [key]})
    if r.status_code >= 400 and r.status_code != 404:
        raise AiHubError(f"AI hub key revoke failed: {r.text[:200]}")


def key_info(key: str) -> dict:
    """Usage for one key, shaped for the account card: {spend, requests, rpm_limit, models}."""
    r = _request("GET", "/key/info", params={"key": key})
    if r.status_code >= 400:
        raise AiHubError(f"AI hub: {r.text[:200]}")
    info = (r.json() or {}).get("info") or {}
    return {
        "spend": info.get("spend"),
        "rpm_limit": info.get("rpm_limit"),
        "models": info.get("models") or [],
    }
