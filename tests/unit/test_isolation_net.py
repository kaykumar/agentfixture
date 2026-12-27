"""The network pieces of container isolation, on real localhost sockets: the sidecar program and the host relays
and egress proxy. No Docker needed."""

import http.server
import json
import socket
import struct
import subprocess
import sys
import threading

import pytest

from agentfixture.guard import EgressBlocked
from agentfixture.isolation import sidecar
from agentfixture.isolation.proxy import EgressProxy, Relay, _split_hostport


# -- helpers --------------------------------------------------------------------------------------------------------
class Echo:
    """A TCP server on 127.0.0.1 that sends back what it gets, upper-cased."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    @staticmethod
    def _one(conn):
        with conn:
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                conn.sendall(data.upper())

    def close(self):
        self.sock.close()


@pytest.fixture
def echo():
    e = Echo()
    yield e
    e.close()


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):  # noqa: N802
        _Handler.seen.append((self.path, dict(self.headers)))
        body = b"hello from upstream"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def upstream():
    _Handler.seen = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def talk(port, data, host="127.0.0.1"):
    with socket.create_connection((host, port), timeout=5) as c:
        try:
            c.sendall(data)
            c.shutdown(socket.SHUT_WR)
        except TimeoutError:
            raise
        except OSError:  # the relay already dropped us (Linux: EPIPE, ECONNRESET or ENOTCONN)
            return b""
        out = b""
        while True:
            try:
                chunk = c.recv(65536)
            except TimeoutError:  # a hang is a failure, not a drop
                raise
            except OSError:  # closed with our bytes unread
                return out
            if not chunk:
                return out
            out += chunk


def query(name, qtype=1, flags=0x0100, qid=0x1234):
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    return struct.pack(">HHHHHH", qid, flags, 1, 0, 0, 0) + q + struct.pack(">HH", qtype, 1)


def events(text):
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


# -- sidecar --------------------------------------------------------------------------------------------------------
def test_parse_map():
    assert sidecar.parse_map("8123=host.docker.internal:40001") == (8123, ("host.docker.internal", 40001))
    assert sidecar.parse_map("80=[fd00::1]:9") == (80, ("fd00::1", 9))
    for bad in ("8123", "x=h:1", "1=h:x", "1=:2"):
        with pytest.raises(ValueError):
            sidecar.parse_map(bad)


def test_dns_answer_is_nxdomain_with_the_question():
    reply, name = sidecar.dns_answer(query("Api.Example.com"))
    assert name == "Api.Example.com"
    qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", reply[:12])
    assert (qid, qd, an, ns, ar) == (0x1234, 1, 0, 0, 0)
    assert flags & 0x8000 and flags & 0x0100 and flags & 0xF == 3  # a response, RD echoed, NXDOMAIN
    assert reply[12:] == query("Api.Example.com")[12:]


def test_dns_answer_edge_cases():
    assert sidecar.dns_answer(b"short") == (None, None)
    assert sidecar.dns_answer(query("a.b", flags=0x8000)) == (None, None)  # a response, not a query
    reply, name = sidecar.dns_answer(query("a.b", flags=0x2000))  # opcode 4 (notify): not implemented
    assert name == "a.b" and struct.unpack(">H", reply[2:4])[0] & 0xF == 4
    compressed = struct.pack(">HHHHHH", 1, 0, 1, 0, 0, 0) + b"\xc0\x0c" + b"\x00\x01\x00\x01"
    reply, name = sidecar.dns_answer(compressed)
    assert name is None and struct.unpack(">H", reply[2:4])[0] & 0xF == 1  # FORMERR
    truncated = struct.pack(">HHHHHH", 1, 0, 1, 0, 0, 0) + b"\x05ab"
    assert sidecar.dns_answer(truncated)[1] is None
    no_end = struct.pack(">HHHHHH", 1, 0, 1, 0, 0, 0) + b"\x01a"
    assert sidecar.dns_answer(no_end)[1] is None
    no_type = struct.pack(">HHHHHH", 1, 0, 1, 0, 0, 0) + b"\x01a\x00"
    reply, name = sidecar.dns_answer(no_type)
    assert name is None and struct.unpack(">H", reply[2:4])[0] & 0xF == 1


def test_dns_server_answers_and_reports_each_name_once(capsys):
    dns = sidecar.DNSServer("127.0.0.1", 0)
    dns.start()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as c:
            c.settimeout(5)
            for qtype in (1, 28):  # A then AAAA, as resolvers send them
                c.sendto(query("evil.example", qtype), ("127.0.0.1", dns.port))
                reply, _ = c.recvfrom(4096)
                assert struct.unpack(">H", reply[2:4])[0] & 0xF == 3
            c.sendto(b"\x00" * 4, ("127.0.0.1", dns.port))  # junk: ignored
            c.sendto(query("other.example"), ("127.0.0.1", dns.port))
            c.recvfrom(4096)
    finally:
        dns.close()
    names = [e["name"] for e in events(capsys.readouterr().out) if e["event"] == "dns"]
    assert names == ["evil.example", "other.example"]


def test_forwarder(echo):
    fw = sidecar.Forwarder(("127.0.0.1", echo.port))
    port = fw.listen("127.0.0.1", 0)
    fw.start()
    try:
        assert talk(port, b"ping") == b"PING"
        dead = sidecar.Forwarder(("127.0.0.1", free_port()), connect_timeout=1)
        dport = dead.listen("127.0.0.1", 0)
        dead.start()
        assert talk(dport, b"ping") == b""  # nothing upstream: the connection just closes
        dead.close()
    finally:
        fw.close()
    with pytest.raises(OSError):
        sidecar.Forwarder(("127.0.0.1", 1)).listen("256.0.0.1", 0)


def test_block_ip():
    calls = []

    def ok(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert sidecar.block_ip("172.30.0.1", run=ok) == (True, "")
    assert calls == [["ip", "route", "add", "unreachable", "172.30.0.1/32"]]
    exists = lambda argv, **kw: subprocess.CompletedProcess(argv, 2, "", "RTNETLINK answers: File exists")  # noqa: E731
    assert sidecar.block_ip("1.2.3.4", run=exists)[0] is True
    denied = lambda argv, **kw: subprocess.CompletedProcess(argv, 2, "", "Operation not permitted")  # noqa: E731
    assert sidecar.block_ip("1.2.3.4", run=denied) == (False, "Operation not permitted")

    def missing(argv, **kw):
        raise FileNotFoundError("no ip command")

    assert sidecar.block_ip("1.2.3.4", run=missing) == (False, "no ip command")


def test_flush_ipv6():
    calls = []

    def ok(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert sidecar.flush_ipv6(run=ok, interfaces=["lo", "eth0", "eth1"]) == (True, "")
    assert calls == [["ip", "-6", "addr", "flush", "dev", "eth0"], ["ip", "-6", "addr", "flush", "dev", "eth1"]]
    bad = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "Operation not permitted")  # noqa: E731
    assert sidecar.flush_ipv6(run=bad, interfaces=["eth0"]) == (False, "eth0: Operation not permitted")

    def missing(argv, **kw):
        raise FileNotFoundError("no ip command")

    assert sidecar.flush_ipv6(run=missing, interfaces=["eth0"]) == (False, "eth0: no ip command")
    assert sidecar.flush_ipv6(run=ok)[0] in (True, False)  # this machine's own interfaces, through the stub


def test_main_local_mode(echo, capsys, monkeypatch):
    monkeypatch.setattr(sidecar, "block_ip", lambda ip: (True, ""))
    monkeypatch.setattr(sidecar, "flush_ipv6", lambda: (True, ""))
    port = free_port()
    assert sidecar.main(["local", "--map", f"{port}=127.0.0.1:{echo.port}", "--listen", "127.0.0.1",
                         "--dns", "--dns-port", "0", "--block-ip", "172.30.0.1", "--no-ipv6"], forever=False) == 0
    evs = events(capsys.readouterr().out)
    assert evs[0] == {"event": "locked", "ip": "172.30.0.1", "ok": True, "error": ""}
    assert evs[1] == {"event": "ipv6", "ok": True, "error": ""}
    ready = evs[-1]
    assert ready["event"] == "ready" and ready["ports"] == [port] and ready["dns"] > 0
    assert talk(port, b"hi") == b"HI"


def test_main_default_listen_addresses(echo, capsys, monkeypatch):
    port = free_port()
    # local mode tries 127.0.0.1 and ::1; a missing ::1 is fine
    assert sidecar.main(["local", "--map", f"{port}=127.0.0.1:{echo.port}"], forever=False) == 0
    assert events(capsys.readouterr().out)[-1]["listen"] == ["127.0.0.1", "::1"]
    monkeypatch.setattr(sidecar, "own_address", lambda: "127.0.0.1")
    gport = free_port()
    assert sidecar.main(["gateway", "--map", f"{gport}=127.0.0.1:{echo.port}"], forever=False) == 0
    assert events(capsys.readouterr().out)[-1]["listen"] == ["127.0.0.1"]
    assert talk(gport, b"x") == b"X"


def test_main_reports_errors(capsys, echo):
    assert sidecar.main(["local", "--map", "nonsense"], forever=False) == 1
    assert events(capsys.readouterr().out)[-1]["event"] == "error"
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:
        port = busy.getsockname()[1]
        assert sidecar.main(["local", "--map", f"{free_port()}=127.0.0.1:1", "--map", f"{port}=127.0.0.1:1",
                             "--listen", "127.0.0.1"], forever=False) == 1
    finally:
        busy.close()
    assert "error" in [e["event"] for e in events(capsys.readouterr().out)]


def test_the_script_runs_as_python_c(echo):
    """The containers start it as ``python3 -c <source> ...``: do exactly that with this interpreter."""
    from agentfixture.isolation import sidecar_source

    port = free_port()
    proc = subprocess.Popen([sys.executable, "-c", sidecar_source(), "gateway", "--listen", "127.0.0.1",
                             "--map", f"{port}=127.0.0.1:{echo.port}"], stdout=subprocess.PIPE, text=True)
    try:
        ready = json.loads(proc.stdout.readline())
        assert ready["event"] == "ready" and ready["ports"] == [port]
        assert talk(port, b"through a real process") == b"THROUGH A REAL PROCESS"
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def test_own_address():
    assert sidecar.own_address().count(".") == 3


# -- host relays ----------------------------------------------------------------------------------------------------
def test_relay_forwards_and_filters_peers(echo):
    relay = Relay(("127.0.0.1", echo.port)).start()
    try:
        assert talk(relay.port, b"abc") == b"ABC"
        relay.allowed_peers = {"10.9.9.9"}
        assert talk(relay.port, b"abc") == b""  # not the gateway: dropped
        relay.allowed_peers = {"127.0.0.1"}
        assert talk(relay.port, b"abc") == b"ABC"
    finally:
        relay.stop()
    held = socket.socket()  # bound but not listening: connections are refused, and nothing else can take the port
    held.bind(("127.0.0.1", 0))
    dead = Relay(("127.0.0.1", held.getsockname()[1]), connect_timeout=1).start()
    try:
        assert talk(dead.port, b"x") == b""
    finally:
        dead.stop()
        held.close()
    with pytest.raises(OSError):
        Relay(("127.0.0.1", 1), host="256.1.1.1").start()


def test_relay_stop_closes_open_connections(echo):
    relay = Relay(("127.0.0.1", echo.port)).start()
    c = socket.create_connection(("127.0.0.1", relay.port), timeout=5)
    c.sendall(b"a")
    assert c.recv(10) == b"A"
    relay.stop()
    relay.stop()
    assert c.recv(10) == b""
    c.close()


# -- egress proxy ---------------------------------------------------------------------------------------------------
@pytest.fixture
def blocked():
    return []


def make_proxy(allow, blocked, **kw):
    return EgressProxy(allow, lambda h, p: blocked.append((h, p)), **kw).start()


def test_connect_to_an_allowed_host(echo, blocked):
    proxy = make_proxy(["localhost"], blocked)
    try:
        out = talk(proxy.port, f"CONNECT localhost:{echo.port} HTTP/1.1\r\nHost: x\r\n\r\nearly".encode())
        assert out.startswith(b"HTTP/1.1 200 Connection established\r\n\r\n")
        assert out.endswith(b"EARLY")
        assert proxy.connections == [("localhost", echo.port)] and blocked == []
    finally:
        proxy.stop()


def test_connect_to_a_blocked_host(blocked):
    proxy = make_proxy(["api.anthropic.com"], blocked)
    try:
        out = talk(proxy.port, b"CONNECT evil.example:443 HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403 Forbidden") and b"evil.example:443" in out
        assert blocked == [("evil.example", 443)] and proxy.connections == []
        talk(proxy.port, b"CONNECT [2001:db8::1]:8443 HTTP/1.1\r\n\r\n")
        talk(proxy.port, b"CONNECT bare.example HTTP/1.1\r\n\r\n")
        assert blocked[1:] == [("2001:db8::1", 8443), ("bare.example", 443)]
    finally:
        proxy.stop()


def test_plain_http_through_the_proxy(upstream, blocked):
    port = upstream.server_address[1]
    proxy = make_proxy(["localhost"], blocked)
    try:
        req = (f"GET http://user@localhost:{port}/a/b?q=1 HTTP/1.1\r\nHost: localhost:{port}\r\n"
               "Proxy-Connection: keep-alive\r\nProxy-Authorization: Basic eA==\r\nX-Keep: yes\r\n\r\n")
        out = talk(proxy.port, req.encode())
        assert out.startswith(b"HTTP/1.0 200") or out.startswith(b"HTTP/1.1 200")
        assert out.endswith(b"hello from upstream")
        path, headers = _Handler.seen[0]
        assert path == "/a/b?q=1" and headers["X-Keep"] == "yes" and headers["Connection"] == "close"
        assert "Proxy-Connection" not in headers and "Proxy-Authorization" not in headers
        out = talk(proxy.port, f"GET http://localhost:{port} HTTP/1.1\r\n\r\n".encode())
        assert _Handler.seen[1][0] == "/"
        out = talk(proxy.port, b"GET http://blocked.example/x HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403") and blocked == [("blocked.example", 80)]
    finally:
        proxy.stop()


def test_bad_requests(blocked):
    proxy = make_proxy(["*"], blocked)
    try:
        for req in (b"GET https://x.example/ HTTP/1.1\r\n\r\n", b"GET /relative HTTP/1.1\r\n\r\n",
                    b"nonsense\r\n\r\n", b"CONNECT :443 HTTP/1.1\r\n\r\n", b"CONNECT h:x HTTP/1.1\r\n\r\n"):
            assert talk(proxy.port, req).startswith(b"HTTP/1.1 400"), req
        assert blocked == []
    finally:
        proxy.stop()


def test_head_too_large(blocked):
    proxy = make_proxy(["*"], blocked)
    try:
        out = talk(proxy.port, b"GET http://a/ HTTP/1.1\r\n" + b"X: " + b"a" * (70 * 1024))
        assert out.startswith(b"HTTP/1.1 400") and b"too large" in out
    finally:
        proxy.stop()


def test_names_that_resolve_to_loopback_need_an_exact_entry(echo, blocked):
    proxy = make_proxy(["local*"], blocked)  # matches "localhost" by glob only
    try:
        out = talk(proxy.port, f"CONNECT localhost:{echo.port} HTTP/1.1\r\n\r\n".encode())
        assert out.startswith(b"HTTP/1.1 403") and b"local or link-local" in out
        assert blocked == [("localhost", echo.port)]
    finally:
        proxy.stop()


def test_upstream_down_is_a_502(blocked):
    proxy = make_proxy(["localhost"], blocked, connect_timeout=2)
    try:
        out = talk(proxy.port, f"CONNECT localhost:{free_port()} HTTP/1.1\r\n\r\n".encode())
        assert out.startswith(b"HTTP/1.1 502") and blocked == []
    finally:
        proxy.stop()


def test_in_process_guard_blocks_are_not_reported_twice(monkeypatch, blocked):
    proxy = make_proxy(["*"], blocked)

    def guarded(host, port):
        raise EgressBlocked("blocked by deny_egress")

    monkeypatch.setattr(proxy, "_connect", guarded)
    try:
        assert talk(proxy.port, b"CONNECT a.example:443 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 403")
        assert blocked == []
    finally:
        proxy.stop()


def test_a_failing_on_block_still_answers():
    def boom(host, port):
        raise RuntimeError("listener broke")

    proxy = EgressProxy([], boom).start()
    try:
        assert talk(proxy.port, b"CONNECT a.example:443 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 403")
    finally:
        proxy.stop()


def test_client_that_hangs_up_early(blocked):
    proxy = make_proxy(["*"], blocked, read_timeout=2)
    try:
        assert talk(proxy.port, b"CONNECT a").startswith(b"HTTP/1.1 400")
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as c:
            c.close()  # nothing sent at all
    finally:
        proxy.stop()


def test_split_hostport():
    assert _split_hostport("[::1]:8443", 443) == ("::1", 8443)
    assert _split_hostport("[::1]", 443) == ("::1", 443)
    assert _split_hostport("h.example", 80) == ("h.example", 80)
    assert _split_hostport("h.example:81", 80) == ("h.example", 81)
    for bad in (":80", "h:x", "[]:1"):
        with pytest.raises(ValueError):
            _split_hostport(bad, 80)
