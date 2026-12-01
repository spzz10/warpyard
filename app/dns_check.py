"""DNS ownership/reachability pre-check for custom domains. A domain can only get an ACME
HTTP-01 cert at the edge if it actually resolves there, so 'does it resolve to the edge IP?'
is both the rate-limit guard and the de-facto proof-of-ownership. A CNAME to the edge host
resolves through to the same A record, so a single 'resolves to EDGE_IP' check covers both the
subdomain (CNAME) and apex (A) cases."""

import socket

import httpx

from app.config import get_settings


def _doh_a_records(hostname: str) -> list[str] | None:
    """A records for `hostname` from a public resolver over DNS-over-HTTPS (CNAMEs are chased
    by the resolver). None = the lookup itself failed, so the caller falls back to the system
    resolver. Asking a public resolver matters: the LAN resolver negative-caches a name that was
    looked up before its record existed, which left a freshly pointed domain 'pending' for up
    to an hour (found 2026-09-16)."""
    url = get_settings().DNS_DOH_URL
    if not url:
        return None
    try:
        r = httpx.get(
            url, params={"name": hostname, "type": "A"}, headers={"Accept": "application/dns-json"}, timeout=4
        )
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("Status") not in (0, 3):  # NOERROR / NXDOMAIN
        return None
    return [a.get("data", "") for a in data.get("Answer") or [] if isinstance(a, dict) and a.get("type") == 1]


def resolves_to_edge(hostname: str) -> bool:
    """True if `hostname` resolves (A / through CNAME) to the edge's public IP."""
    edge_ip = get_settings().EDGE_IP
    records = _doh_a_records(hostname)
    if records is not None:
        return edge_ip in records
    try:
        infos = socket.getaddrinfo(hostname, None, family=socket.AF_INET, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    return any(info[4][0] == edge_ip for info in infos)


def required_record(hostname: str) -> dict:
    """The DNS record the user must create to point `hostname` at us. Apex (one label before
    the public suffix, roughly) needs an A record; anything deeper uses a CNAME to the edge."""
    s = get_settings()
    is_apex = hostname.count(".") <= 1
    if is_apex:
        return {"type": "A", "name": hostname, "value": s.EDGE_IP}
    return {"type": "CNAME", "name": hostname, "value": s.EDGE_HOST}
