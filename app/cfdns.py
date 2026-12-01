"""Cloudflare DNS, SRV records only — so a Minecraft (Java) server answers at
<name>.<base domain> with no port. Off unless CF_DNS_TOKEN and CF_ZONE_ID are set; the token
should be scoped to DNS edit on the one zone.

Only records this module created are ever touched: they carry COMMENT, and listing filters
on it, so a hand-made SRV record in the zone is invisible here."""

import logging

import httpx

from app.config import get_settings

log = logging.getLogger("warpyard.cfdns")
API = "https://api.cloudflare.com/client/v4"
COMMENT = "warpyard-srv"
PREFIX = "_minecraft._tcp."


class DnsError(RuntimeError):
    pass


def enabled() -> bool:
    s = get_settings()
    return bool(s.CF_DNS_TOKEN and s.CF_ZONE_ID)


def _call(method: str, path: str, **kw) -> dict:
    s = get_settings()
    try:
        r = httpx.request(
            method,
            f"{API}/zones/{s.CF_ZONE_ID}/dns_records{path}",
            headers={"Authorization": f"Bearer {s.CF_DNS_TOKEN}"},
            timeout=15,
            **kw,
        )
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise DnsError(f"cloudflare unreachable: {e}") from e
    if not data.get("success"):
        raise DnsError(f"cloudflare {method} {path or '/'}: {data.get('errors')}")
    return data


def list_srv() -> dict[str, dict]:
    """{record name: {"id", "port", "target"}} for the SRV records this platform owns."""
    out: dict[str, dict] = {}
    page = 1
    while True:
        data = _call("GET", "", params={"type": "SRV", "per_page": 500, "page": page})
        for rec in data.get("result") or []:
            if rec.get("comment") != COMMENT or not str(rec.get("name", "")).startswith(PREFIX):
                continue
            d = rec.get("data") or {}
            out[rec["name"]] = {"id": rec["id"], "port": d.get("port"), "target": str(d.get("target", "")).rstrip(".")}
        info = data.get("result_info") or {}
        if page >= int(info.get("total_pages") or 1):
            return out
        page += 1


def create_srv(name: str, target: str, port: int) -> str:
    data = _call(
        "POST",
        "",
        json={
            "type": "SRV",
            "name": name,
            "data": {"priority": 0, "weight": 5, "port": int(port), "target": target},
            "ttl": 300,
            "comment": COMMENT,
        },
    )
    return data["result"]["id"]


def delete_srv(record_id: str) -> None:
    _call("DELETE", f"/{record_id}")
