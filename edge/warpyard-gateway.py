#!/usr/bin/env python3
"""Warpyard SSH gateway — runs ON the edge box, one SSH server (default :2222) doing two jobs.

1. Jump host (servers without a port number):
       ssh -J ssh.example.com:2222 root@web1
   The member proves who they are to the gateway with an SSH key registered on their
   account; the gateway then opens a plain TCP channel to THAT member's server and nothing
   else. The SSH session to the server itself runs end to end inside that channel, with the
   server's own host key and the member's own key — the gateway holds no credential for any
   tenant and never sees the session.

2. Tunnels (a local dev port on a public URL, no server needed):
       ssh -p 2222 -R 80:localhost:3000 myapp@tunnel.example.com
   The login name is a tunnel the member created in the dashboard. The gateway listens on
   that tunnel's loopback port (the edge's Caddy terminates HTTPS for <name>.<base domain>
   and proxies there) and carries each request down the SSH connection. With nobody
   attached, the same port answers a small "tunnel is offline" page.

Who may do what comes from the control plane, per connection:
    POST {CP}/edge/ssh-auth   {"public_key": "<type> <blob>"}
        -> {"servers": {label: {"upstream": "ip:22", "allow": [cidr, …]}}, "tunnels": {name: port}}
    GET  {CP}/edge/routes     -> … "tunnels": [{"name", "hostname", "port"}]

Config via env:
  WARPYARD_CP_URL        control plane over WireGuard, e.g. http://192.0.2.55:8000
  WARPYARD_EDGE_TOKEN    shared bearer (control plane EDGE_SYNC_TOKEN)
  WARPYARD_BASE_DOMAIN   default example.com
  WARPYARD_GW_PORT       default 2222
  WARPYARD_GW_HOSTKEY    default /var/lib/warpyard-gateway/host_key (created on first start)
  WARPYARD_POLL          seconds between tunnel-list polls (default 15)
"""

import asyncio
import ipaddress
import json
import os
import re
import sys
import time
import urllib.request

import asyncssh

CP_URL = os.environ.get("WARPYARD_CP_URL", "http://192.0.2.55:8000")
TOKEN = os.environ.get("WARPYARD_EDGE_TOKEN", "")
BASE_DOMAIN = os.environ.get("WARPYARD_BASE_DOMAIN", "example.com").lower()
PORT = int(os.environ.get("WARPYARD_GW_PORT", "2222"))
HOSTKEY = os.environ.get("WARPYARD_GW_HOSTKEY", "/var/lib/warpyard-gateway/host_key")
POLL = int(os.environ.get("WARPYARD_POLL", "15"))
# loopback ports this process may listen on for tunnels — whatever the control plane says,
# nothing outside this band is ever bound (mirrors TUNNEL_PORT_BASE in app/config.py)
TUNNEL_PORTS = range(21000, 22000)
GRANT_TTL = 10  # seconds a control-plane answer is reused for one key
MAX_CONNS_PER_IP = 20
_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_UPSTREAM_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})")

OFFLINE_PAGE = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>Tunnel offline</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
    "background:#0e1115;color:#f7f8fa;font-family:ui-sans-serif,system-ui,sans-serif}div{max-width:440px;"
    "padding:2rem;text-align:center}p{color:#9aa3b0}code{font-family:ui-monospace,monospace}</style>"
    "<div><h1>Tunnel offline</h1><p>Nothing is connected to this tunnel right now. It comes back the "
    "moment its owner runs the <code>ssh -R</code> command again.</p></div>"
)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _http(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{CP_URL}{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 — fixed control-plane URL
        return json.load(r)


async def cp(method: str, path: str, body: dict | None = None) -> dict:
    return await asyncio.get_running_loop().run_in_executor(None, _http, method, path, body)


# ── pure helpers (unit-tested in tests/test_gateway.py) ──────────────────────────────
def server_label(dest_host: str) -> str:
    """The server a jump targets: `web1`, `web1.wy` and `web1.<base domain>` are the same."""
    host = (dest_host or "").strip().lower().rstrip(".")
    for suffix in (".wy", "." + BASE_DOMAIN):
        if host.endswith(suffix):
            host = host[: -len(suffix)]
    return host if _NAME_RE.fullmatch(host) else ""


def ip_allowed(peer: str, allow: list) -> bool:
    """An empty allow-list means anyone; otherwise the peer must sit inside one of the CIDRs
    (the server's SSH firewall rule — the jump must not be a way around it)."""
    if not allow:
        return True
    try:
        addr = ipaddress.ip_address(peer)
        if addr.version == 6 and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
    except ValueError:
        return False
    for cidr in allow:
        try:
            if addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def parse_upstream(value: str) -> tuple[str, int] | None:
    """('10.66.0.30', 22) from 'ip:port' — only a literal private tenant address is accepted."""
    m = _UPSTREAM_RE.fullmatch(value or "")
    if not m:
        return None
    try:
        addr = ipaddress.ip_address(m.group(1))
    except ValueError:
        return None
    port = int(m.group(2))
    if not addr.is_private or addr.is_loopback or not 0 < port < 65536:
        return None
    return str(addr), port


def pick_tunnel(username: str, listen_host: str, tunnels: dict) -> str:
    """Which tunnel a `-R` request means: the bind name if it is one (`-R myapp:80:…`), else
    the login name (`myapp@tunnel…`), else the only tunnel the member has."""
    for candidate in ((listen_host or "").lower(), (username or "").lower()):
        if candidate in tunnels:
            return candidate
    return next(iter(tunnels)) if len(tunnels) == 1 else ""


# ── tunnel listeners ─────────────────────────────────────────────────────────────────
class Hub:
    """Loopback listeners for every tunnel the control plane knows, plus who is attached."""

    def __init__(self) -> None:
        self.listeners: dict[int, asyncio.AbstractServer] = {}
        self.attached: dict[int, tuple[asyncssh.SSHServerConnection, str, int]] = {}
        self.hostnames: dict[int, str] = {}

    async def sync(self, tunnels: list) -> None:
        want = {}
        for t in tunnels:
            port = t.get("port")
            if isinstance(port, int) and port in TUNNEL_PORTS:
                want[port] = str(t.get("hostname", ""))
        for port in set(self.listeners) - set(want):
            self.listeners.pop(port).close()
            self.detach(port)
        for port in set(want) - set(self.listeners):
            try:
                self.listeners[port] = await asyncio.start_server(
                    lambda r, w, p=port: self.handle(p, r, w), "127.0.0.1", port
                )
            except OSError as e:
                log(f"tunnel port {port}: {e}")
        self.hostnames = want

    def attach(self, port: int, conn, listen_host: str, listen_port: int) -> None:
        old = self.attached.get(port)
        if old and old[0] is not conn:
            old[0].close()  # a newer session takes the tunnel over
        self.attached[port] = (conn, listen_host, listen_port)

    def detach(self, port: int, conn=None) -> None:
        cur = self.attached.get(port)
        if cur and (conn is None or cur[0] is conn):
            del self.attached[port]

    async def handle(self, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        cur = self.attached.get(port)
        try:
            if cur is None:
                body = OFFLINE_PAGE.encode()
                writer.write(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/html; charset=utf-8\r\n"
                    b"Cache-Control: no-store\r\nRetry-After: 15\r\nConnection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
                return
            conn, listen_host, listen_port = cur
            try:
                s_reader, s_writer = await conn.open_connection(listen_host, listen_port, "127.0.0.1", 0)
            except (asyncssh.Error, OSError):
                return
            await splice(reader, writer, s_reader, s_writer)
        finally:
            writer.close()


async def _pump(src, dst) -> None:
    try:
        while data := await src.read(65536):
            dst.write(data)
            await dst.drain()
    except (asyncssh.Error, OSError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            dst.write_eof()
        except (asyncssh.Error, OSError, RuntimeError, NotImplementedError):
            pass


async def splice(a_reader, a_writer, b_reader, b_writer) -> None:
    """Copy both directions until both sides are done, then close both."""
    try:
        await asyncio.gather(_pump(a_reader, b_writer), _pump(b_reader, a_writer))
    finally:
        for w in (a_writer, b_writer):
            try:
                w.close()
            except (asyncssh.Error, OSError, RuntimeError):
                pass


HUB = Hub()
_grants: dict[str, tuple[float, dict]] = {}
_conns_per_ip: dict[str, int] = {}


async def grant_for(public_key: str, *, fresh: bool = False) -> dict:
    """What the holder of this key may reach — {} for a key no member has registered."""
    now = time.monotonic()
    hit = _grants.get(public_key)
    if hit and not fresh and now - hit[0] < GRANT_TTL:
        return hit[1]
    try:
        grant = await cp("POST", "/edge/ssh-auth", {"public_key": public_key})
    except Exception as e:  # noqa: BLE001 — control plane down = nobody gets in, and say why
        log(f"ssh-auth lookup failed: {e}")
        return {}
    if len(_grants) > 2000:
        _grants.clear()
    _grants[public_key] = (now, grant if isinstance(grant, dict) else {})
    return _grants[public_key][1]


class TunnelListener(asyncssh.SSHListener):
    """What the client's `-R` holds on to: the real listener is the hub's loopback port."""

    def __init__(self, conn, port: int, listen_port: int) -> None:
        super().__init__()
        self._conn, self._port, self._listen_port = conn, port, listen_port

    def get_port(self) -> int:
        return self._listen_port

    def close(self) -> None:
        HUB.detach(self._port, self._conn)

    async def wait_closed(self) -> None:
        return None


class Bridge(asyncssh.SSHTCPSession):
    """One jump: the member's direct-tcpip channel on one side, the server's sshd on the other.
    Bytes only — the SSH session inside is between the member and their server."""

    def __init__(self, u_reader: asyncio.StreamReader, u_writer: asyncio.StreamWriter) -> None:
        self._u_reader, self._u_writer = u_reader, u_writer
        self._chan = None
        self._task: asyncio.Task | None = None
        self._can_write = asyncio.Event()
        self._can_write.set()

    def connection_made(self, chan) -> None:
        self._chan = chan
        self._task = asyncio.ensure_future(self._upstream_to_client())

    async def _upstream_to_client(self) -> None:
        try:
            while data := await self._u_reader.read(65536):
                await self._can_write.wait()
                self._chan.write(data)
            self._chan.write_eof()
        except (asyncssh.Error, OSError):
            self._chan.close()

    def data_received(self, data, datatype) -> None:
        self._u_writer.write(data)
        # a server slower than the client: stop reading the channel until its buffer drains
        if self._u_writer.transport.get_write_buffer_size() > 1 << 20:
            self._chan.pause_reading()
            asyncio.ensure_future(self._drained())

    async def _drained(self) -> None:
        try:
            await self._u_writer.drain()
            self._chan.resume_reading()
        except (asyncssh.Error, OSError):
            pass

    def eof_received(self) -> bool:
        try:
            self._u_writer.write_eof()
        except (OSError, RuntimeError):
            pass
        return True  # half-open: the server may still be sending

    def pause_writing(self) -> None:
        self._can_write.clear()

    def resume_writing(self) -> None:
        self._can_write.set()

    def connection_lost(self, exc) -> None:
        self._can_write.set()
        if self._task:
            self._task.cancel()
        try:
            self._u_writer.close()
        except (OSError, RuntimeError):
            pass


class Gateway(asyncssh.SSHServer):
    def connection_made(self, conn) -> None:
        self.conn = conn
        peer = conn.get_extra_info("peername")
        self.peer = peer[0] if peer else ""
        self.username = ""
        self.key = ""
        self.grant: dict = {}
        self.tunnel_ports: list[int] = []
        _conns_per_ip[self.peer] = _conns_per_ip.get(self.peer, 0) + 1
        if _conns_per_ip[self.peer] > MAX_CONNS_PER_IP:
            conn.close()

    def connection_lost(self, exc) -> None:
        left = _conns_per_ip.get(self.peer, 1) - 1
        if left > 0:
            _conns_per_ip[self.peer] = left
        else:
            _conns_per_ip.pop(self.peer, None)
        for port in self.tunnel_ports:
            HUB.detach(port, self.conn)

    def begin_auth(self, username: str) -> bool:
        self.username = username
        return True  # authentication is always required — and it is public-key only

    def public_key_auth_supported(self) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return False

    async def validate_public_key(self, username: str, key) -> bool:
        public_key = " ".join(key.export_public_key("openssh").decode().split()[:2])
        grant = await grant_for(public_key)
        if not grant.get("member"):
            return False
        self.key, self.grant = public_key, grant
        return True

    # ── jump: direct-tcpip to one of the member's own servers, port 22 only ──
    async def connection_requested(self, dest_host: str, dest_port: int, orig_host: str, orig_port: int):
        label = server_label(dest_host)
        server = (self.grant.get("servers") or {}).get(label)
        if server is None and label:  # created after this session authenticated
            self.grant = await grant_for(self.key, fresh=True) or self.grant
            server = (self.grant.get("servers") or {}).get(label)
        upstream = parse_upstream((server or {}).get("upstream", ""))
        if dest_port != 22 or upstream is None:
            raise asyncssh.ChannelOpenError(
                asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED,
                f"{dest_host}:{dest_port} is not one of your running servers (use its name and port 22)",
            )
        if not ip_allowed(self.peer, server.get("allow") or []):
            raise asyncssh.ChannelOpenError(
                asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED,
                f"{label}: SSH is limited to the addresses on its firewall list, and {self.peer} is not one",
            )
        try:
            u_reader, u_writer = await asyncio.wait_for(asyncio.open_connection(*upstream), timeout=10)
        except (OSError, TimeoutError):
            raise asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, f"{label} is not answering on SSH") from None
        return Bridge(u_reader, u_writer)

    # ── tunnel: tcpip-forward for a tunnel this member owns ──
    def server_requested(self, listen_host: str, listen_port: int):
        tunnels = self.grant.get("tunnels") or {}
        name = pick_tunnel(self.username, listen_host, tunnels)
        port = tunnels.get(name)
        if not isinstance(port, int) or port not in TUNNEL_PORTS or port not in HUB.listeners:
            return False
        HUB.attach(port, self.conn, listen_host, listen_port)
        self.tunnel_ports.append(port)
        return TunnelListener(self.conn, port, listen_port or 80)

    def session_requested(self):
        return True  # the status text — see handle_session


async def handle_session(process) -> None:
    """`ssh … myapp@tunnel.example.com` without -N: say what is forwarded, then just sit."""
    server = process.get_extra_info("connection")._owner  # the Gateway of this connection
    lines = [f"  https://{HUB.hostnames.get(p, '?')}  ->  your machine" for p in getattr(server, "tunnel_ports", [])]
    if lines:
        process.stdout.write("Warpyard tunnel is up:\r\n" + "\r\n".join(lines) + "\r\nCtrl-C to stop.\r\n")
    else:
        names = ", ".join(sorted(getattr(server, "grant", {}).get("servers") or {})) or "none running"
        process.stdout.write(
            "Warpyard SSH gateway. No shell here.\r\n"
            f"  Jump to a server:  ssh -J ssh.{BASE_DOMAIN}:{PORT} root@<name>     (yours: {names})\r\n"
            f"  Open a tunnel:     ssh -p {PORT} -R 80:localhost:3000 <tunnel>@tunnel.{BASE_DOMAIN}\r\n"
        )
        process.exit(0)
        return
    try:
        while True:
            data = await process.stdin.read(64)
            if not data:  # no stdin (ssh -n, a service unit): the tunnel lives as long as the connection
                await process.channel.wait_closed()
                return
            if "\x03" in data or "\x04" in data:
                break
    except (asyncssh.Error, OSError):
        pass
    process.exit(0)


async def poll_tunnels() -> None:
    while True:
        try:
            state = await cp("GET", "/edge/routes")
            await HUB.sync(state.get("tunnels") or [])
        except Exception as e:  # noqa: BLE001 — keep serving attached tunnels across blips
            log(f"tunnel poll error: {e}")
        await asyncio.sleep(POLL)


def ensure_host_key() -> str:
    if not os.path.exists(HOSTKEY):
        os.makedirs(os.path.dirname(HOSTKEY), mode=0o700, exist_ok=True)
        asyncssh.generate_private_key("ssh-ed25519").write_private_key(HOSTKEY)
        os.chmod(HOSTKEY, 0o600)
    return HOSTKEY


async def main() -> None:
    await asyncssh.create_server(
        Gateway,
        "",
        PORT,
        server_host_keys=[ensure_host_key()],
        reuse_address=True,  # restart while clients linger in TIME_WAIT
        process_factory=handle_session,
        login_timeout=30,
        keepalive_interval=30,
        keepalive_count_max=4,
        agent_forwarding=False,
        x11_forwarding=False,
        allow_scp=False,
    )
    log(f"warpyard gateway listening on :{PORT}")
    await poll_tunnels()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
