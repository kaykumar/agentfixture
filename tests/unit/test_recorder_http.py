"""The HTTP recording proxy against fake upstreams: forwarding byte for byte, framing, errors, HTTP/2 and gRPC."""

from __future__ import annotations

import hashlib
import http.client
import os
import tempfile
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentfixture import Env
from agentfixture.recorder import Recorder, httpproxy, summaries
from agentfixture.recorder._net import Reader, close, connect
from agentfixture.recorder.h2 import PREFACE, Decoder, HPACKError, Session, huffman_decode
from agentfixture.recorder.httpproxy import HTTPProxy


# -- fakes -----------------------------------------------------------------------------------------------------------

class Upstream:
    """A TCP server that runs ``handler(sock, reader)`` for each connection in a thread."""

    def __init__(self, handler):
        self.handler = handler
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self.conns: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            self.conns.append(conn)
            threading.Thread(target=self._run, args=(conn,), daemon=True).start()

    def _run(self, conn):
        try:
            self.handler(conn, Reader(conn))
        except OSError:
            pass
        finally:
            close(conn)

    def close(self):
        self.sock.close()
        for c in self.conns:
            close(c)


def read_request(r: Reader) -> tuple[bytes, bytes] | None:
    """(head, body) of one request with a Content-Length body (or none)."""
    head = r.read_until(b"\r\n\r\n", 65536)
    if head is None:
        return None
    length = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    return head, (r.read_exact(length) if length else b"")


class Echo(BaseHTTPRequestHandler):
    """Answers with the request body (or a description of the request), keep-alive."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0], 16)
                if not size:
                    while self.rfile.readline() not in (b"\r\n", b""):
                        pass
                    return bytes(out)
                out += self.rfile.read(size)
                self.rfile.read(2)
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _answer(self, status: int, body: bytes, ctype: str = "application/octet-stream", extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Host", self.headers.get("Host", ""))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_PUT(self):
        body = self._body()
        self._answer(200, body)

    do_POST = do_PUT

    def do_GET(self):
        if self.path.startswith("/missing"):
            self._answer(404, b"<Error><Code>NoSuchKey</Code><Message>The key does not exist</Message></Error>",
                         "application/xml")
        elif self.path.startswith("/redirect"):
            self._answer(308, b"", extra=[("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere?x=1")])
        elif self.path.startswith("/chunked"):
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            for part in (b"hello ", b"chunked ", b"world"):
                self.wfile.write(b"%x;ext=1\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\nX-Trailer: yes\r\n\r\n")
        elif self.path.startswith("/nocontent"):
            self.send_response(204)
            self.end_headers()
        else:
            self._answer(200, b'{"path": "%s", "token": "secret-value"}' % self.path.encode(), "application/json")

    do_HEAD = do_GET


class _Server(ThreadingHTTPServer):
    request_queue_size = 128  # the default backlog of 5 makes macOS reset connections when 16 clients connect at once


@pytest.fixture
def echo():
    server = _Server(("127.0.0.1", 0), Echo)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


class Sink(list):
    def __call__(self, call):
        self.append(call)

    def wait(self, n, timeout=5.0):
        deadline = time.monotonic() + timeout
        while len(self) < n and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(self) >= n, f"expected {n} calls, got {self}"
        return self


@pytest.fixture
def proxies():
    made = []

    def make(target, summarize=None, service="http"):
        sink = Sink()
        p = HTTPProxy(target, sink, summarize, service=service).start()
        made.append(p)
        return p, sink

    yield make
    for p in made:
        p.stop()


def raw(proxy, data: bytes = b"") -> socket.socket:
    s = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
    if data:
        s.sendall(data)
    return s


def recv_all(s: socket.socket) -> bytes:
    out = bytearray()
    while True:
        try:
            data = s.recv(65536)
        except (socket.timeout, OSError):
            break
        if not data:
            break
        out += data
    s.close()
    return bytes(out)


# -- HTTP/1.1 ----------------------------------------------------------------------------------------------------------

def test_keep_alive_bodies_are_byte_identical_and_host_is_preserved(echo, proxies):
    p, sink = proxies(echo, summaries.aws, "aws")
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=10)
    big = os.urandom(3 * 1024 * 1024 + 17)
    conn.request("PUT", "/bucket/big.bin", body=big, headers={"Content-Type": "application/octet-stream"})
    resp = conn.getresponse()
    got = resp.read()
    assert resp.status == 200 and hashlib.sha256(got).digest() == hashlib.sha256(big).digest()
    assert resp.getheader("X-Host") == f"127.0.0.1:{p.port}"  # the client's Host went through unchanged
    for i in range(3):
        conn.request("GET", f"/bucket/k{i}?prefix=a&X-Amz-Signature=deadbeef")
        r = conn.getresponse()
        assert r.status == 200 and r.read().startswith(b'{"path": "/bucket/k')
    conn.request("HEAD", "/bucket/k0")
    r = conn.getresponse()
    assert r.status == 200 and r.read() == b"" and int(r.getheader("Content-Length")) > 0
    conn.request("GET", "/nocontent")
    assert conn.getresponse().status == 204
    conn.close()
    sink.wait(6)
    put, get = sink[0], sink[1]
    assert (put.service, put.operation, put.mutating, put.error) == ("s3", "PutObject", True, None)
    assert put.args["params"] == {"Bucket": "bucket", "Key": "big.bin", "bytes": len(big)}
    assert put.args["request"] == f"<{len(big)} bytes, application/octet-stream>"
    assert put.result["status"] == 200 and put.result["bytes_sent"] == put.result["bytes_received"] == len(big)
    assert get.operation == "GetObject" and not get.mutating
    assert get.args["query"] == {"prefix": "a", "X-Amz-Signature": "***"}
    assert get.result["response"].endswith('"token": "***"}')  # previews are redacted
    assert sink[4].operation == "HeadObject" and sink[4].result["bytes_received"] == 0
    assert sink[5].result["status"] == 204


def test_one_upstream_connection_per_client_connection():
    def handler(sock, r):
        while read_request(r) is not None:
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    up = Upstream(handler)
    sink = Sink()
    p = HTTPProxy(up.url, sink).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
        for _ in range(5):
            conn.request("GET", "/x")
            assert conn.getresponse().read() == b"ok"
        conn.close()
        assert up.connections == 1
        sink.wait(5)
    finally:
        p.stop()
        up.close()


def test_chunked_requests_and_responses(echo, proxies):
    p, sink = proxies(echo)
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=10)
    parts = [os.urandom(70_000), b"", os.urandom(5)]
    conn.request("POST", "/upload", body=iter([x for x in parts if x]), encode_chunked=True,
                 headers={"Transfer-Encoding": "chunked"})
    r = conn.getresponse()
    assert r.read() == b"".join(parts)
    conn.request("GET", "/chunked")
    r = conn.getresponse()
    assert r.read() == b"hello chunked world"
    conn.close()
    sink.wait(2)
    assert sink[0].result["bytes_sent"] == 70_005 and sink[0].operation == "POST /upload"
    assert sink[1].result["bytes_received"] == 19 and sink[1].result["response"] == "hello chunked world"


def test_large_bodies_keep_only_a_prefix(echo, proxies):
    p, sink = proxies(echo)
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=10)
    body = b'{"text": "' + b"a" * 200_000 + b'"}'
    conn.request("PUT", "/doc", body=body, headers={"Content-Type": "application/json"})
    assert conn.getresponse().read() == body
    sink.wait(1)
    assert sink[0].args["request"].endswith("…") and len(sink[0].args["request"]) == 300


def test_streamed_responses_are_not_held_back(proxies):
    go = threading.Event()

    def handler(sock, r):
        read_request(r)
        sock.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nfirst\r\n")
        go.wait(5)
        sock.sendall(b"6\r\nsecond\r\n0\r\n\r\n")

    up = Upstream(handler)
    p, sink = proxies(up.url)
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
    conn.request("GET", "/events")
    r = conn.getresponse()
    assert r.read1(100) == b"first"  # arrived before the upstream finished
    assert not sink
    go.set()
    assert r.read() == b"second"
    sink.wait(1)
    assert sink[0].result["bytes_received"] == 11
    up.close()


def test_close_delimited_and_http10_responses(proxies):
    def handler(sock, r):
        read_request(r)
        sock.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\nuntil the end")

    up = Upstream(handler)
    p, sink = proxies(up.url)
    s = raw(p, b"GET /old HTTP/1.0\r\nHost: x\r\n\r\n")
    assert recv_all(s).endswith(b"\r\n\r\nuntil the end")
    sink.wait(1)
    assert sink[0].result["bytes_received"] == 13 and sink[0].error is None
    up.close()


def test_100_continue(proxies, monkeypatch):
    seen = []

    def handler(sock, r):
        while True:
            head = r.read_until(b"\r\n\r\n", 65536)
            if head is None:
                return
            seen.append(head)
            if b"/too-big" in head:
                sock.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\n\r\n")
                continue
            if b"/ignore" not in head:
                sock.sendall(b"HTTP/1.1 103 Early Hints\r\nLink: </x>\r\n\r\nHTTP/1.1 100 Continue\r\n\r\n")
            body = r.read_exact(4)
            sock.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 4\r\n\r\n" + body)

    up = Upstream(handler)
    p, sink = proxies(up.url)
    s = raw(p, b"PUT /a HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\n")
    r = Reader(s)
    assert r.read_until(b"\r\n\r\n", 9999).startswith(b"HTTP/1.1 103")
    assert r.read_until(b"\r\n\r\n", 9999) == b"HTTP/1.1 100 Continue\r\n\r\n"
    s.sendall(b"body")
    assert r.read_until(b"\r\n\r\n", 9999).startswith(b"HTTP/1.1 201") and r.read_exact(4) == b"body"
    # an emulator that never says 100 Continue still gets the body, after a short wait
    monkeypatch.setattr(httpproxy, "CONTINUE_WAIT", 0.1)
    s.sendall(b"PUT /ignore HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\nbody")
    assert r.read_until(b"\r\n\r\n", 9999).startswith(b"HTTP/1.1 201") and r.read_exact(4) == b"body"
    # an early final answer goes back, and the connection ends (the body may still be on its way)
    s.sendall(b"PUT /too-big HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\n")
    assert r.read_until(b"\r\n\r\n", 9999).startswith(b"HTTP/1.1 413")
    assert r.read_some() == b""
    sink.wait(3)
    assert [c.result["status"] for c in sink] == [201, 201, 413]
    assert sink[2].error == "HTTP 413" and sink[2].result["bytes_sent"] == 0
    up.close()


def test_upgrades_become_tunnels(proxies):
    def handler(sock, r):
        read_request(r)
        sock.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        while True:
            data = r.read_some()
            if not data:
                return
            sock.sendall(data.upper())

    up = Upstream(handler)
    p, sink = proxies(up.url)
    s = raw(p, b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
    r = Reader(s)
    assert r.read_until(b"\r\n\r\n", 9999).startswith(b"HTTP/1.1 101")
    s.sendall(b"ping")
    assert r.read_exact(4) == b"PING"
    s.close()
    sink.wait(1)
    assert sink[0].result["status"] == 101
    up.close()


def test_locations_pointing_at_the_emulator_point_at_the_proxy(echo, proxies):
    p, sink = proxies(echo)
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
    conn.request("GET", "/redirect")
    r = conn.getresponse()
    r.read()
    assert r.status == 308 and r.getheader("Location") == p.url + "/elsewhere?x=1"


def test_errors_are_logged(echo, proxies):
    p, sink = proxies(echo, summaries.aws, "aws")
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
    conn.request("GET", "/missing/key", headers={"Authorization": "AWS4-HMAC-SHA256 Credential=k/20260101/us-east-1/s3/"
                                                                  "aws4_request, Signature=x"})
    assert conn.getresponse().read().startswith(b"<Error>")
    sink.wait(1)
    assert sink[0].error == "HTTP 404: NoSuchKey: The key does not exist" and not sink[0].mutating
    assert "Authorization" not in str(sink[0].args)


def test_unreachable_or_missing_upstream_is_a_502():
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()
    for target in (f"http://127.0.0.1:{port}", None):
        sink = Sink()
        p = HTTPProxy(target, sink).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
            conn.request("POST", "/x", body=b"data")
            r = conn.getresponse()
            assert r.status == 502 and b"isn't answering" in r.read()
            sink.wait(1)
            assert sink[0].result["status"] == 502 and sink[0].error.startswith("upstream unreachable")
            assert not sink[0].mutating
        finally:
            p.stop()


def test_upstream_closing_early_or_mid_response(proxies):
    def handler(sock, r):
        head, _ = read_request(r)
        if b"/silent" in head:
            return
        if b"/garbage" in head:
            sock.sendall(b"NOT HTTP AT ALL\r\n\r\n")
            return
        if b"/badlength" in head:
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: nope\r\n\r\n")
            return
        if b"/badchunk" in head:
            sock.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n")
            return
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nContent-Type: text/plain\r\n\r\nonly ten b")

    up = Upstream(handler)
    p, sink = proxies(up.url)
    s = raw(p, b"GET /silent HTTP/1.1\r\nHost: x\r\n\r\n")
    assert recv_all(s).startswith(b"HTTP/1.1 502 Bad Gateway")
    for path in ("/garbage", "/badlength"):
        s = raw(p, f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        recv_all(s)
    s = raw(p, b"GET /badchunk HTTP/1.1\r\nHost: x\r\n\r\n")
    assert recv_all(s).startswith(b"HTTP/1.1 200")
    s = raw(p, b"GET /short HTTP/1.1\r\nHost: x\r\n\r\n")
    assert recv_all(s).endswith(b"only ten b")
    sink.wait(5)
    assert sink[0].error == "the emulator closed the connection before answering"
    assert sink[3].error == "the emulator closed the connection mid-response"
    assert sink[4].error == "the emulator closed the connection mid-response"
    assert sink[4].result["bytes_received"] == 10 and sink[4].result["response"] == "only ten b"
    up.close()


def test_client_leaving_mid_request(proxies):
    got = threading.Event()

    def handler(sock, r):
        r.read_until(b"\r\n\r\n", 65536)
        got.set()
        r.read_some()

    up = Upstream(handler)
    p, sink = proxies(up.url)
    s = raw(p, b"PUT /x HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\nonly some")
    got.wait(5)
    s.close()
    sink.wait(1)
    assert sink[0].error == "the client closed the connection mid-request" and sink[0].args["request"] == "only some"
    up.close()


def test_bad_requests_get_a_400_and_reach_nobody(proxies):
    up = Upstream(lambda sock, r: None)
    p, sink = proxies(up.url)
    for bad in (b"GET / HTTP/1.1\r\nno colon here\r\n\r\n", b"GET /\r\n\r\n",
                b"GET / HTTP/1.1\r\nContent-Length: 1, 2\r\n\r\n", b"GET / HTTP/1.1\r\nTransfer-Encoding: gzip\r\n\r\n",
                b"GET / HTTP/1.1\r\nX-Big: " + b"a" * 70_000 + b"\r\n\r\n"):
        s = raw(p, bad)
        assert recv_all(s).startswith(b"HTTP/1.1 400 Bad Request")
    s = raw(p, b"GET / HTTP/1.1\r\nX: a\r\n folded\r\n\r\n")  # obsolete line folding is still understood
    s.close()
    raw(p).close()  # connect and leave without a word
    # Only the folded request may reach the emulator. Whether it's logged depends on who hangs up first: this
    # client, or the emulator (which never answers), so allow that one entry.
    assert up.connections <= 1 and len(sink) <= 1
    assert all(c.args.get("path") == "/" and c.args.get("method") == "GET" for c in sink), sink
    up.close()


def test_bad_chunked_requests_close_the_connection(proxies):
    def handler(sock, r):
        r.read_until(b"\r\n\r\n", 65536)
        while r.read_some():
            pass

    up = Upstream(handler)
    p, sink = proxies(up.url)
    for body in (b"zz\r\n", b"4\r\nab", b"1\r\na\r\n0\r\n", b"%s\r\n" % (b"1" * 5000)):
        s = raw(p, b"POST /x HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
        s.shutdown(socket.SHUT_WR)
        recv_all(s)
    s = raw(p, b"POST /x HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n" + b"X: " + b"a" * 70_000)
    s.shutdown(socket.SHUT_WR)
    recv_all(s)
    sink.wait(5)
    assert all(c.error == "the client closed the connection mid-request" for c in sink)
    up.close()


def test_reconnects_when_the_emulator_dropped_an_idle_connection(proxies):
    def handler(sock, r):
        read_request(r)
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")  # claims keep-alive, then hangs up

    up = Upstream(handler)
    p, sink = proxies(up.url)
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
    for _ in range(3):
        conn.request("GET", "/x")
        assert conn.getresponse().read() == b"ok"
        time.sleep(0.1)
    assert up.connections == 3
    up.close()


def test_summarizer_failures_and_skips_and_sink_failures(echo, proxies):
    def broken(req, resp):
        raise RuntimeError("bug")

    p, sink = proxies(echo, broken, "svc")
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
    conn.request("DELETE", "/thing")
    conn.getresponse().read()
    sink.wait(1)
    assert (sink[0].service, sink[0].operation) == ("svc", "DELETE /thing")
    q, qsink = proxies(echo, lambda req, resp: None)
    conn = http.client.HTTPConnection("127.0.0.1", q.port, timeout=5)
    conn.request("GET", "/internal")
    assert conn.getresponse().status == 200
    time.sleep(0.1)
    assert not qsink

    def angry(call):
        raise RuntimeError("sink bug")

    r = HTTPProxy(echo, angry).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", r.port, timeout=5)
        conn.request("GET", "/fine")
        assert conn.getresponse().status == 200
    finally:
        r.stop()
    assert repr(sink[0]).startswith("<Call svc.DELETE /thing")


def test_stopping_closes_connections(echo):
    sink = Sink()
    p = HTTPProxy(echo, sink).start()
    assert p.running and p.address == f"127.0.0.1:{p.port}"
    s = raw(p)
    time.sleep(0.1)
    p.stop()
    assert recv_all(s) == b"" and not p.running
    with pytest.raises(OSError, match="stopping"):
        p.track(socket.socket())


def test_unix_socket_connect_and_errors():
    path = os.path.join(tempfile.mkdtemp(prefix="af", dir="/tmp"), "s")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()
    s = connect(path)
    s.close()
    server.close()
    with pytest.raises(OSError):
        connect(path)
    close(None)


# -- recording into a run -------------------------------------------------------------------------------------------

def test_recorder_logs_into_the_run_under_its_lock_from_many_threads(echo):
    env = Env.builder("rec").build()
    with env.run() as run:
        rec = Recorder(run, "store", on_call=lambda call: 1 / 0)  # a broken hook doesn't lose the entry
        p = rec.http(echo, "blob", summaries.azure("blob"))

        def client(i):
            conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=10)
            for j in range(10):
                conn.request("PUT", f"/devstoreaccount1/c/{i}-{j}", body=b"x" * j,
                             headers={"Authorization": "SharedKey devstoreaccount1:c2lnbmF0dXJl",
                                      "x-ms-blob-type": "BlockBlob"})
                assert conn.getresponse().read() == b"x" * j
            conn.close()

        with ThreadPoolExecutor(16) as pool:
            list(pool.map(client, range(16)))
        deadline = time.monotonic() + 5
        while len(run.direct) < 160 and time.monotonic() < deadline:
            time.sleep(0.01)
        rec.stop()
        assert not p.running
        seqs = [a.seq for a in run.log]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        direct = run.direct
        assert direct.count() == 160 and direct.where(operation="PutBlob", status=200).count() == 160
        first = run.actions.where(kind="direct").first()
        assert first.component == "store" and first.op == "blob.PutBlob" and first.actor == "agent"
        assert first.kind == "direct" and first.mutating
        rec2 = direct.where(lambda r: r["params"]["blob"] == "3-4").first()
        assert rec2["params"]["container"] == "c" and rec2["service"] == "blob"
        assert rec2["method"] == "PUT" and rec2["duration_ms"] >= 0 and rec2["component"] == "store"
        assert "SharedKey" not in str([a.to_dict() for a in run.log])
        assert not run.actions.where(kind="tool", component="store").exists()


# -- HTTP/2 and gRPC ---------------------------------------------------------------------------------------------------

def frame(ftype: int, flags: int, sid: int, payload: bytes) -> bytes:
    return len(payload).to_bytes(3, "big") + bytes([ftype, flags]) + sid.to_bytes(4, "big") + payload


def literal(fields) -> bytes:
    """An HPACK block of literal fields without indexing and without Huffman (all short)."""
    out = bytearray()
    for name, value in fields:
        out += b"\x00" + bytes([len(name)]) + name.encode() + bytes([len(value)]) + value.encode()
    return bytes(out)


# Encoded with the reference ``hpack`` package (Huffman strings, dynamic table entries reused across blocks).
REQ1 = bytes.fromhex("8386449a62639e6a0abd76c68b635fb857d76c74191396c635db1d0644ff418a089d5c0b8170dc780f375f8b1d75d"
                     "0620d263d4c4d65644082497f864d833505b11f408cf2b4c73ccb0eb32c4a0c5a93929a85abf499cf530cae1129"
                     "35959180aee83f")
REQ2 = bytes.fromhex("8386449862639e6a0abd76c68b635fb857dd6c6825868cb631aeda28c2c1c0")
RESP = [bytes.fromhex(h) for h in ("885f8b1d75d0620d263d4c4d6564", "40889acac8b21234da8f810740899acac8b5254207317f80",
                                   "88c0", "7f00816f7f008bde7acc452a3a5494f6d527")]


def test_hpack_decoding():
    d = Decoder()
    assert d.decode(bytes.fromhex("828684418cf1e3c2e5f23a6ba0ab90f4ff")) == [
        (":method", "GET"), (":scheme", "http"), (":path", "/"), (":authority", "www.example.com")]  # RFC 7541 C.4.1
    assert d.decode(bytes.fromhex("828684be5886a8eb10649cbf"))[-1] == ("cache-control", "no-cache")  # C.4.2
    assert d.decode(bytes.fromhex("828785bf408825a849e95ba97d7f8925a849e95bb8e8b4bf"))[-1] == (
        "custom-key", "custom-value")  # C.4.3
    c = Decoder()
    first = dict(c.decode(REQ1))
    assert first[":path"] == "/google.pubsub.v1.Publisher/Publish" and first["x-goog-api-client"].startswith("gl-python")
    assert dict(c.decode(REQ2))[":path"] == "/google.pubsub.v1.Subscriber/Pull"
    small = Decoder(max_size=64)
    small.decode(b"\x40" + bytes([3]) + b"abc" + bytes([40]) + b"v" * 40)  # bigger than the table: evicted at once
    assert small.table == [] and small.size == 0
    small.decode(b"\x20")  # size update to 0
    assert small.max_size == 0
    assert Decoder().decode(b"\x0f\x20\x03abc") == [("max-forwards", "abc")]  # name index 47, a two-byte integer
    for bad in (b"\xff", b"\xbe", b"\x00\x05ab", b"\x7f\xff\xff\xff\xff\xff\xff", b"\x00\x81\xff"):
        with pytest.raises(HPACKError):
            Decoder().decode(bad)
    with pytest.raises(HPACKError, match="EOS"):
        huffman_decode(b"\xff\xff\xff\xff")
    with pytest.raises(HPACKError, match="padding"):
        huffman_decode(b"\x00")


def test_h2_session_tracks_streams():
    done = []
    s = Session(done.append, clock=lambda: 1.0)
    s.client.feed(PREFACE[:10])
    s.client.feed(PREFACE[10:] + frame(0x4, 0, 0, b""))
    # HEADERS split across CONTINUATION, padded and with priority
    block = literal([(":method", "POST"), (":path", "/svc/Up"), ("content-type", "application/grpc")])
    payload = bytes([2]) + b"\x00\x00\x00\x00\x10" + block[:5]
    s.client.feed(frame(0x1, 0x8 | 0x20, 1, payload + b"\x00\x00"))
    s.client.feed(frame(0x9, 0x4, 1, block[5:]))
    s.client.feed(frame(0x0, 0x1, 1, b"12345")[:12])
    s.client.feed(frame(0x0, 0x1, 1, b"12345")[12:])
    s.server.feed(frame(0x1, 0x4, 1, literal([(":status", "200")])))
    s.server.feed(frame(0x0, 0, 1, b"abc"))
    s.server.feed(frame(0x0, 0x1, 1, b""))
    assert done[0]["sent"] == 5 and done[0]["received"] == 3 and done[0]["response"] == [(":status", "200")]
    s.client.feed(frame(0x1, 0x4, 3, literal([(":path", "/x")])))
    s.client.feed(frame(0x3, 0, 3, b"\x00\x00\x00\x08"))
    assert done[1]["reset"] == 8
    s.client.feed(frame(0x3, 0, 99, b""))  # reset of an unknown stream
    s.client.feed(frame(0x9, 0x4, 7, b""))  # stray CONTINUATION
    s.server.feed(frame(0x1, 0x5, 77, literal([(":status", "200")])))  # answer to an unknown stream
    s.server.feed(frame(0x0, 0x1, 77, b"zz"))
    s.client.feed(frame(0x1, 0x4, 5, literal([(":path", "/open")])))
    s.client.feed(frame(0x1, 0x4, 9, b"\xff"))  # undecodable: later blocks aren't trusted either
    assert s.broken
    s.client.feed((1 << 21).to_bytes(3, "big") + b"\x04\x00\x00\x00\x00\x00")
    assert s.client.dead
    s.client.feed(b"more")
    s.close()
    assert [d["id"] for d in done[2:]] == [5, 9] and all(d["unfinished"] for d in done[2:])


def h2_server(responses):
    """A fake HTTP/2 server: answers each request stream with ``responses[path]`` (header blocks and DATA)."""

    def handler(sock, r):
        assert r.read_exact(len(PREFACE)) == PREFACE
        sock.sendall(frame(0x4, 0, 0, b""))
        dec = Decoder()
        while True:
            head = r.read_exact(9)
            if head is None:
                return
            length, ftype, _flags, sid = int.from_bytes(head[:3], "big"), head[3], head[4], int.from_bytes(head[5:], "big")
            payload = r.read_exact(length) if length else b""
            if ftype == 0x1:
                path = dict(dec.decode(payload))[":path"]
                for kind, flags_out, data in responses[path]:
                    sock.sendall(frame(kind, flags_out, sid, data))

    return Upstream(handler)


def test_grpc_calls_are_logged_from_the_frames(proxies):
    up = h2_server({
        "/google.pubsub.v1.Publisher/Publish": [(0x1, 0x4, RESP[0]), (0x0, 0, b"\x00\x00\x00\x00\x02ok"),
                                                (0x1, 0x5, RESP[1])],
        "/google.pubsub.v1.Subscriber/Pull": [(0x1, 0x4, RESP[2]), (0x1, 0x5, RESP[3])],
        "/plain": [(0x1, 0x5, literal([(":status", "404")]))],
        "/hang": [(0x1, 0x4, literal([(":status", "200")]))],
    })
    p, sink = proxies(up.url, service="pubsub")
    s = raw(p)
    s.sendall(PREFACE[:3])
    time.sleep(0.05)
    s.sendall(PREFACE[3:] + frame(0x4, 0, 0, b""))
    s.sendall(frame(0x1, 0x4, 1, REQ1) + frame(0x0, 0x1, 1, b"\x00\x00\x00\x00\x03abc"))
    s.sendall(frame(0x1, 0x4, 3, REQ2) + frame(0x0, 0x1, 3, b"\x00\x00\x00\x00\x00"))
    s.sendall(frame(0x1, 0x5, 5, literal([(":method", "GET"), (":path", "/plain")])))
    s.sendall(frame(0x1, 0x5, 7, literal([(":method", "GET"), (":path", "/hang")])))
    sink.wait(3)
    s.close()
    sink.wait(4)
    by_op = {c.operation: c for c in sink}
    pub = by_op["Publish"]
    assert pub.service == "pubsub" and pub.mutating and pub.error is None
    assert pub.args["path"] == "/google.pubsub.v1.Publisher/Publish" and pub.args["method"] == "POST"
    assert pub.result["protocol"] == "grpc" and pub.result["grpc_status"] == 0 and pub.result["status"] == 200
    assert pub.result["bytes_sent"] == 8 and pub.result["bytes_received"] == 7
    pull = by_op["Pull"]
    assert pull.error == "gRPC NOT_FOUND: Topic not found" and pull.result["grpc_status"] == 5 and not pull.mutating
    plain = by_op["GET /plain"]
    assert plain.result["protocol"] == "h2" and plain.error == "HTTP 404"
    assert by_op["GET /hang"].error == "the connection closed before the response ended"
    up.close()


def test_h2_upstream_unreachable(proxies):
    p, sink = proxies(None, service="firestore")
    s = raw(p, PREFACE)
    recv_all(s)
    sink.wait(1)
    assert sink[0].operation == "http2.connect" and sink[0].error.startswith("upstream unreachable")
    s = raw(p, b"PRI * HTTP/2")  # a preface cut short
    s.close()


def test_h2_streams_without_a_path_and_resets(proxies):
    up = h2_server({"/r": [(0x3, 0, b"\x00\x00\x00\x02")]})
    p, sink = proxies(up.url, service="x")
    s = raw(p, PREFACE + frame(0x4, 0, 0, b""))
    s.sendall(frame(0x1, 0x4, 1, literal([(":path", "/r"), ("content-type", "application/grpc")])))
    sink.wait(1)
    assert sink[0].error == "stream reset (HTTP/2 error 2)" and sink[0].result["status"] is None
    session_done = []
    sess = Session(session_done.append)
    sess.client.feed(PREFACE + frame(0x1, 0x4, 1, literal([("a", "b")])))
    sess.close()
    p._record_stream(session_done[0])
    sink.wait(2)
    assert sink[1].operation == "http2.stream"
    s.close()
    up.close()


def test_either_side_leaving_while_bodies_flow(proxies):
    def handler(sock, r):
        head = r.read_until(b"\r\n\r\n", 65536)
        if b"/hangup" in head:
            return  # leaves while the client is still uploading
        if b"/bighead" in head:
            sock.sendall(b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70_000 + b"\r\n\r\n")
            return
        if b"/te" in head:
            sock.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\n")
            return
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000000\r\n\r\n")
        try:
            while True:
                sock.sendall(b"x" * 65536)
        except OSError:
            pass

    up = Upstream(handler)
    p, sink = proxies(up.url)
    s = raw(p, b"PUT /hangup HTTP/1.1\r\nHost: x\r\nContent-Length: 50000000\r\n\r\n")
    try:
        for _ in range(800):
            s.sendall(b"y" * 65536)
    except OSError:
        pass
    s.close()
    for path in ("/bighead", "/te"):
        recv_all(raw(p, f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()))
    s = raw(p, b"GET /stream HTTP/1.1\r\nHost: x\r\n\r\n")
    r = Reader(s)
    r.read_until(b"\r\n\r\n", 9999)
    r.read_exact(100_000)
    s.close()
    sink.wait(4)
    errors = [c.error for c in sink]
    assert errors[0] == "the emulator closed the connection before answering" and sink[0].result["bytes_sent"] > 0
    assert errors[1] == errors[2] == "the emulator closed the connection before answering"
    assert errors[3] == "the client closed the connection mid-response" and sink[3].result["bytes_received"] >= 100_000
    up.close()


def test_direct_calls_in_checks_and_the_run(echo):
    from agentfixture.scenario.core import check_scope
    from agentfixture.scenario.expr import compile_expr

    with Env.builder("rec").build().run() as run:
        rec = Recorder(run, "aws")
        p = rec.http(echo, "aws", summaries.aws)
        conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
        conn.request("PUT", "/invoices/2026/01.pdf", body=b"pdf")
        conn.getresponse().read()
        conn.request("GET", "/missing/x")
        conn.getresponse().read()
        deadline = time.monotonic() + 5
        while len(run.direct) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        rec.stop()
        scope = check_scope(run)
        for src, want in [
            ('direct.where(service="s3", operation="PutObject").count()', 1),
            ('direct.where(mutating=True).first().params.Key', "2026/01.pdf"),
            ('direct.where(error=None).count() == 1 and actions.where(kind="direct").count() == 2', True),
            ('direct.where(status=404).first().error', "HTTP 404: NoSuchKey: The key does not exist"),
        ]:
            assert compile_expr(src, ["direct", "actions", "now"]).evaluate(scope) == want, src
        put = run.direct.first()
        assert put["op"] == "s3.PutObject" and put["component"] == "aws" and put["actor"] == "agent"
        assert put["seq"] == run.log[-2].seq and put["path"] == "/invoices/2026/01.pdf"
        assert run.log[-1].to_dict()["kind"] == "direct"


def test_a_busy_run_never_holds_up_the_proxy(echo):
    from agentfixture.integrations._common import run_lock

    with Env.builder("rec").build().run() as run:
        rec = Recorder(run, "svc")
        p = rec.http(echo, "svc")
        with run_lock(run):  # e.g. a tool call that runs the agent code making these requests
            done = []

            def agent_code():
                conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
                for i in range(5):
                    conn.request("PUT", f"/k{i}", body=b"x")
                    done.append(conn.getresponse().read())

            t = threading.Thread(target=agent_code)
            t.start()
            t.join(10)
            assert len(done) == 5 and not run.direct.exists()
        deadline = time.monotonic() + 5
        while len(run.direct) < 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert run.direct.values("path") == [f"/k{i}" for i in range(5)]
        with run_lock(run):
            conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=5)
            conn.request("GET", "/last")
            conn.getresponse().read()
            time.sleep(0.05)
            rec.stop()  # flushes what's queued (the lock is reentrant)
        assert run.direct.values("path")[-1] == "/last"
