"""The host side of container isolation: relays to the run's services, and the egress proxy.

Both listen on an address the gateway container can reach (the Docker bridge's address on Linux, 127.0.0.1 with
Docker Desktop) and, when told the gateway's address, accept connections from it alone.

``Relay`` forwards each connection to one fixed loopback service (the run's MCP endpoint, an emulator's recording
proxy). ``EgressProxy`` is an HTTP proxy (``CONNECT host:port`` for HTTPS and anything else, absolute-form
``GET http://...`` for plain HTTP) that lets through only hosts on its allow-list. Every other request gets a
``403`` and is reported through ``on_block``, which the isolation layer turns into an ``egress_blocked`` finding.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import socket
import threading
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from ..guard import EgressBlocked
from .sidecar import splice

MAX_HEAD = 64 * 1024
HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive"}


class _Server:
    """A TCP listener on ``(host, 0)`` that hands each accepted connection to ``handle`` in its own thread."""

    def __init__(self, host: str = "127.0.0.1", allowed_peers: Iterable[str] | None = None):
        self.host = host
        self.allowed_peers: set[str] | None = set(allowed_peers) if allowed_peers is not None else None
        self.port = 0
        self._sock: socket.socket | None = None
        self._conns: set[socket.socket] = set()
        self._lock = threading.Lock()

    def start(self) -> Any:
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            s.bind((self.host, 0))
            s.listen(128)
        except OSError:
            s.close()
            raise
        self._sock = s
        self.port = s.getsockname()[1]
        threading.Thread(target=self._accept, args=(s,), name=f"agentfixture-isolation-{self.port}",
                         daemon=True).start()
        return self

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                conn, peer = listener.accept()
            except OSError:
                return
            if self.allowed_peers is not None and peer[0] not in self.allowed_peers:
                conn.close()
                continue
            with self._lock:
                self._conns.add(conn)
            threading.Thread(target=self._run, args=(conn,), daemon=True).start()

    def _run(self, conn: socket.socket) -> None:
        try:
            self.handle(conn)
        except OSError:
            pass
        finally:
            with self._lock:
                self._conns.discard(conn)
            try:
                conn.close()
            except OSError:  # pragma: no cover
                pass

    def handle(self, conn: socket.socket) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def stop(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        with self._lock:
            conns, self._conns = self._conns, set()
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Relay(_Server):
    """Forwards every connection to ``target`` (a loopback service on the host)."""

    def __init__(self, target: tuple[str, int], host: str = "127.0.0.1", allowed_peers: Iterable[str] | None = None,
                 connect_timeout: float = 10.0):
        super().__init__(host, allowed_peers)
        self.target = target
        self.connect_timeout = connect_timeout

    def handle(self, conn: socket.socket) -> None:
        try:
            upstream = socket.create_connection(self.target, timeout=self.connect_timeout)
        except OSError:
            return
        upstream.settimeout(None)
        splice(conn, upstream)


def _split_hostport(value: str, default: int) -> tuple[str, int]:
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, sep, port = value.rpartition(":")
        if not sep:
            host, port = value, ""
    if not host:
        raise ValueError(f"no host in {value!r}")
    if port and not port.isdigit():
        raise ValueError(f"bad port in {value!r}")
    return host, int(port) if port else default


def _special(ip: str) -> bool:
    """Loopback, link-local (cloud metadata), unspecified or multicast: never reached through a host name."""
    addr = ipaddress.ip_address(ip.split("%")[0])
    return addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast


class EgressProxy(_Server):
    """An HTTP proxy that only reaches hosts matching ``allow`` (glob patterns, like ``deny_egress``).

    Unlike the in-process guard nothing is allowed implicitly, localhost included: the agent reaches the run's own
    services through the relays, not through here. A host name that resolves to a loopback or link-local address
    (169.254.169.254, say) is refused unless that exact name is on the list. ``on_block(host, port)`` is called for
    each refused request. ``connections`` lists the ``(host, port)`` pairs that went through.
    """

    def __init__(self, allow: Iterable[str], on_block: Callable[[str, int], None], host: str = "127.0.0.1",
                 allowed_peers: Iterable[str] | None = None, connect_timeout: float = 15.0,
                 read_timeout: float = 30.0):
        super().__init__(host, allowed_peers)
        self.allow = [a.lower().rstrip(".") for a in allow]
        self.on_block = on_block
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.connections: list[tuple[str, int]] = []

    def host_allowed(self, host: str) -> bool:
        h = host.lower().rstrip(".")
        return any(fnmatch.fnmatch(h, pat) for pat in self.allow)

    def _block(self, host: str, port: int) -> None:
        try:
            self.on_block(host, port)
        except Exception:  # reporting must never keep the proxy from answering
            pass

    def _connect(self, host: str, port: int) -> socket.socket:
        exact = host.lower().rstrip(".") in self.allow
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        usable = [i for i in infos if exact or not _special(str(i[4][0]))]
        if not usable:
            raise PermissionError(f"{host} resolves only to local or link-local addresses")
        last: OSError | None = None
        for family, kind, proto, _, addr in usable:
            s = socket.socket(family, kind, proto)
            s.settimeout(self.connect_timeout)
            try:
                s.connect(addr)
            except OSError as e:
                s.close()
                last = e
                continue
            s.settimeout(None)
            return s
        assert last is not None
        raise last

    def _read_head(self, conn: socket.socket) -> tuple[bytes, bytes]:
        conn.settimeout(self.read_timeout)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                raise ConnectionError("closed before the request head ended")
            buf += chunk
            if len(buf) > MAX_HEAD and b"\r\n\r\n" not in buf:
                raise ValueError("request head too large")
        conn.settimeout(None)
        head, _, rest = buf.partition(b"\r\n\r\n")
        return head, rest

    @staticmethod
    def _reply(conn: socket.socket, status: str, message: str) -> None:
        body = (message + "\n").encode()
        conn.sendall(f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(body)}"
                     f"\r\nConnection: close\r\nX-Agentfixture: egress-proxy\r\n\r\n".encode() + body)

    def handle(self, conn: socket.socket) -> None:
        try:
            head, rest = self._read_head(conn)
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ")
            if method.upper() == "CONNECT":
                host, port = _split_hostport(target, 443)
                path = ""
            else:
                url = urlsplit(target)
                if url.scheme.lower() != "http" or not url.netloc:
                    raise ValueError("only CONNECT and absolute http:// requests go through this proxy")
                host, port = _split_hostport(url.netloc.rpartition("@")[2], 80)
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        except (ValueError, ConnectionError, socket.timeout, UnicodeDecodeError) as e:
            try:
                self._reply(conn, "400 Bad Request", f"agentfixture egress proxy: {e}")
            except OSError:
                pass
            return
        host = host.strip("[]")
        if not self.host_allowed(host):
            self._block(host, port)
            self._reply(conn, "403 Forbidden", f"agentfixture blocked a connection to {host}:{port} "
                                               "(container isolation is on; the host isn't on the allow-list)")
            return
        try:
            upstream = self._connect(host, port)
        except (EgressBlocked, PermissionError) as e:
            if not isinstance(e, EgressBlocked):  # the in-process guard has already reported its own blocks
                self._block(host, port)
            self._reply(conn, "403 Forbidden", f"agentfixture blocked a connection to {host}:{port}: {e}")
            return
        except OSError as e:
            self._reply(conn, "502 Bad Gateway", f"agentfixture egress proxy couldn't reach {host}:{port}: {e}")
            return
        self.connections.append((host, port))
        if method.upper() == "CONNECT":
            conn.sendall(f"{version} 200 Connection established\r\n\r\n".encode())
            if rest:
                upstream.sendall(rest)
        else:
            headers = [ln for ln in lines[1:] if ln.split(":", 1)[0].strip().lower() not in HOP_HEADERS]
            request = "\r\n".join([f"{method} {path} {version}", *headers, "Connection: close", "", ""])
            upstream.sendall(request.encode("latin-1") + rest)
        splice(conn, upstream)
