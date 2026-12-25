"""The HTTP recording proxy: a reverse proxy for one emulator endpoint that logs every request.

It relays requests byte for byte, including the ``Host`` header (so SigV4 signatures, which cover ``Host``, stay
valid, and emulators that build URLs from ``Host`` hand out URLs that point back at the proxy). One upstream
connection per client connection keeps keep-alive simple. Bodies are streamed in both directions, chunked or not;
only the first ``MAX_BODY`` bytes of each are kept, for the summary and previews. ``Expect: 100-continue`` is
passed on to the emulator, whose ``100 Continue`` (or early final answer) goes back to the client.

Cleartext HTTP/2 with prior knowledge (gRPC) is detected from its preface and relayed untouched while ``h2.py``
reads the frames along the way, so each call is still logged with its method and status. ``101 Switching
Protocols`` (WebSocket, h2c upgrade) turns the connection into a plain tunnel after the 101 is logged.
"""

from __future__ import annotations

import json
import re
import select
import socket
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from . import h2
from ._net import CHUNK, Listener, Reader, TooLarge, close, connect, tunnel
from .summaries import Request, Response, Summarizer, Summary, generic, grpc, preview, redact_query

MAX_HEAD = 65536  # request or response head
MAX_BODY = 65536  # bytes of each body kept for the summary and previews
CONTINUE_WAIT = 1.0  # how long to wait for the emulator's 100 Continue before sending the body anyway


class Call:
    """One recorded request, ready for the action log."""

    __slots__ = ("service", "operation", "mutating", "args", "result", "error")

    def __init__(self, service: str, operation: str, mutating: bool, args: dict[str, Any], result: dict[str, Any],
                 error: str | None = None):
        self.service, self.operation, self.mutating = service, operation, mutating
        self.args, self.result, self.error = args, result, error

    def __repr__(self) -> str:
        return f"<Call {self.service}.{self.operation} error={self.error!r}>"


Sink = Callable[[Call], None]


class _Gone(Exception):
    """One side of the exchange closed the connection (``side`` is "client" or "upstream")."""

    def __init__(self, side: str):
        self.side = side


def _parse_head(head: bytes) -> tuple[str, list[tuple[str, str]]]:
    lines = head.decode("latin-1").split("\r\n")
    while lines and not lines[0]:
        lines.pop(0)
    start, headers = lines[0], []
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in " \t" and headers:  # obsolete line folding
            headers[-1] = (headers[-1][0], headers[-1][1] + " " + line.strip())
            continue
        name, sep, value = line.partition(":")
        if not sep or not name or name != name.strip():
            raise ValueError(f"bad header line {line!r}")
        headers.append((name, value.strip()))
    return start, headers


def _get(headers: list[tuple[str, str]], name: str) -> str:
    return ", ".join(v for k, v in headers if k.lower() == name)


def _tokens(headers: list[tuple[str, str]], name: str) -> set[str]:
    return {t.strip().lower() for t in _get(headers, name).split(",") if t.strip()}


def _framing(headers: list[tuple[str, str]]) -> tuple[bool, int]:
    """(chunked, content length) of a message."""
    te = [t.strip().lower() for t in _get(headers, "transfer-encoding").split(",") if t.strip()]
    if te:
        if te[-1] != "chunked":
            raise ValueError("unsupported Transfer-Encoding")
        return True, 0
    cl = _get(headers, "content-length")
    if not cl:
        return False, 0
    values = {v.strip() for v in cl.split(",")}
    if len(values) != 1 or not next(iter(values)).isdigit():
        raise ValueError("bad Content-Length")
    return False, int(next(iter(values)))


def error_detail(body: bytes) -> str:
    """The readable part of an error body: XML ``<Code>``/``<Message>`` or a JSON ``message``."""
    text = body[:4096].decode("utf-8", "replace").strip()
    if text.startswith("<"):
        found = [m.group(1).strip() for tag in ("Code", "Message")
                 for m in [re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)] if m]
        return ": ".join(found)[:200]
    try:
        data = json.loads(text)
    except ValueError:
        return text.splitlines()[0][:200] if text else ""
    if isinstance(data, dict):
        err = data.get("error", data)
        if isinstance(err, dict):
            msg = err.get("message") or err.get("Message") or err.get("status") or ""
            code = err.get("__type") or err.get("code") or ""
            msg = msg.get("value", "") if isinstance(msg, dict) else msg
            return ": ".join(str(x) for x in (code, msg) if x)[:200]
        return str(err)[:200]
    return ""


class HTTPProxy(Listener):
    """Forwards HTTP from ``127.0.0.1:<port>`` to ``target`` (``http://host:port``) and logs each request.

    ``target`` may be set after construction (the port is known as soon as the proxy exists, which lets an
    emulator be told the public URL before it starts). ``sink`` receives a ``Call`` per request.
    """

    def __init__(self, target: str | None, sink: Sink, summarize: Summarizer | None = None, *, service: str = "http",
                 host: str = "127.0.0.1", port: int = 0):
        super().__init__(host, port)
        self.target = target
        self.sink = sink
        self.service = service
        self.summarize = summarize or generic(service)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _upstream(self) -> tuple[str, int]:
        if not self.target:
            raise OSError("the proxy has no upstream yet")
        u = urlsplit(self.target)
        return u.hostname or "127.0.0.1", u.port or 80

    # -- logging ---------------------------------------------------------------------------------------------------
    def _summary(self, req: Request, resp: Response | None) -> Summary | None:
        try:
            return self.summarize(req, resp)
        except Exception:  # a summarizer bug must never lose the request
            return generic(self.service)(req, resp)

    def record(self, req: Request, resp: Response | None, started: float, error: str | None = None,
               summary: Summary | None = None, extra: dict[str, Any] | None = None) -> None:
        s = summary or self._summary(req, resp)
        if s is None:
            return
        args: dict[str, Any] = {"method": req.method, "path": req.path}
        q = redact_query(req.query)
        if q:
            args["query"] = q
        if s.params:
            args["params"] = s.params
        pv = preview(req.body, req.body_size, req.header("content-type"))
        if pv:
            args["request"] = pv
        status = resp.status if resp is not None else 502
        result: dict[str, Any] = {"status": status or None, "duration_ms": round((time.monotonic() - started) * 1000, 1),
                                  "bytes_sent": req.body_size, "bytes_received": resp.body_size if resp else 0}
        if resp is not None:
            rv = preview(resp.body, resp.body_size, resp.header("content-type"))
            if rv:
                result["response"] = rv
        result.update(extra or {})
        if error is None and status and status >= 400:
            detail = error_detail(resp.body) if resp is not None else ""
            error = f"HTTP {status}" + (f": {detail}" if detail else "")
        try:
            self.sink(Call(s.service, s.operation, s.mutating and error is None, args, result, error))
        except Exception:
            pass

    # -- connections -----------------------------------------------------------------------------------------------
    def handle(self, client: socket.socket) -> None:
        cr = Reader(client)
        if not cr.fill():
            return
        while cr.buf[:3] == b"PRI" and len(cr.buf) < len(h2.PREFACE) and h2.PREFACE.startswith(bytes(cr.buf)):
            if not cr.fill():
                return
        if bytes(cr.buf[:len(h2.PREFACE)]) == h2.PREFACE:
            self._http2(cr)
            return
        conn = _Exchange(self, cr)
        try:
            while conn.one():
                pass
        finally:
            close(conn.up)

    def _http2(self, cr: Reader) -> None:
        started = time.monotonic()
        try:
            up = connect(self._upstream())
        except OSError as e:
            self.record(Request("PRI", "*"), None, started, f"upstream unreachable: {e}",
                        Summary(self.service, "http2.connect", False))
            return
        self.track(up)

        def done(stream: dict[str, Any]) -> None:
            self._record_stream(stream)

        session = h2.Session(done)
        try:
            tunnel(cr, Reader(up), session.client.feed, session.server.feed)
        finally:
            session.close()
            self.untrack(up)
            close(up)

    def _record_stream(self, st: dict[str, Any]) -> None:
        req_h = [(k, v) for k, v in st["headers"] if not k.startswith(":")]
        pseudo = {k: v for k, v in st["headers"] if k.startswith(":")}
        resp_pseudo = {k: v for k, v in st["response"]}
        method, path = pseudo.get(":method", "?"), pseudo.get(":path", "?")
        req = Request(method, path, req_h, b"", st["sent"])
        status = int(resp_pseudo[":status"]) if resp_pseudo.get(":status", "").isdigit() else 0
        resp = Response(status, [(k, v) for k, v in st["response"] if not k.startswith(":")], b"", st["received"])
        extra: dict[str, Any] = {"protocol": "h2"}
        error = None
        if req.header("content-type").startswith("application/grpc"):
            summary: Summary | None = grpc(self.service, path)
            extra["protocol"] = "grpc"
            code = resp_pseudo.get("grpc-status")
            if code is not None and code.isdigit():
                extra["grpc_status"] = int(code)
                if code != "0":
                    error = f"gRPC {GRPC_CODES.get(int(code), code)}: {resp_pseudo.get('grpc-message', '')}".rstrip(": ")
        else:
            summary = self._summary(req, resp)
        if "reset" in st:
            error = error or f"stream reset (HTTP/2 error {st['reset']})"
        elif st.get("unfinished"):
            error = error or "the connection closed before the response ended"
        if path == "?":
            summary = Summary(self.service, "http2.stream", True)
        self.record(req, resp, st["start"], error, summary, extra)


GRPC_CODES = {1: "CANCELLED", 2: "UNKNOWN", 3: "INVALID_ARGUMENT", 4: "DEADLINE_EXCEEDED", 5: "NOT_FOUND",
              6: "ALREADY_EXISTS", 7: "PERMISSION_DENIED", 8: "RESOURCE_EXHAUSTED", 9: "FAILED_PRECONDITION",
              10: "ABORTED", 11: "OUT_OF_RANGE", 12: "UNIMPLEMENTED", 13: "INTERNAL", 14: "UNAVAILABLE",
              15: "DATA_LOSS", 16: "UNAUTHENTICATED"}


class _Exchange:
    """One client connection: reads requests in turn, relays each to the upstream connection and back."""

    def __init__(self, proxy: HTTPProxy, cr: Reader):
        self.p = proxy
        self.cr = cr
        self.client = cr.sock
        self.up: socket.socket | None = None
        self.ur: Reader | None = None
        self.moved = 0  # body bytes relayed so far by the current _relay_body

    def _connect(self) -> None:
        if self.up is not None:
            try:  # did the emulator close our idle connection?
                readable = select.select([self.up], [], [], 0)[0]
            except (OSError, ValueError):
                readable = [True]
            if not readable and not (self.ur is not None and self.ur.buf):
                return
            self.p.untrack(self.up)
            close(self.up)
            self.up = self.ur = None
        self.up = connect(self.p._upstream())
        self.p.track(self.up)
        self.ur = Reader(self.up)

    def _send_client(self, data: bytes) -> None:
        try:
            self.client.sendall(data)
        except OSError:
            raise _Gone("client") from None

    def _send_up(self, data: bytes) -> None:
        assert self.up is not None
        try:
            self.up.sendall(data)
        except OSError:
            raise _Gone("upstream") from None

    def _fail(self, status: int, reason: str) -> None:
        body = f"agentfixture recording proxy: {reason}\n".encode()
        head = (f"HTTP/1.1 {status} {'Bad Gateway' if status == 502 else 'Bad Request'}\r\n"
                f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n")
        try:
            self.client.sendall(head.encode() + body)
        except OSError:
            pass

    def one(self) -> bool:
        """Relay one request and its response. Returns whether the connection stays open for another."""
        try:
            head = self.cr.read_until(b"\r\n\r\n", MAX_HEAD)
        except TooLarge:
            self._fail(400, "request head too large")
            return False
        if head is None:
            return False
        started = time.monotonic()
        try:
            start, headers = _parse_head(head)
            method, target, version = start.split(" ")
            chunked, length = _framing(headers)
        except ValueError as e:
            self._fail(400, f"bad request ({e})")
            return False
        req = Request(method, target, headers)
        body = bytearray()
        conn = _tokens(headers, "connection")
        keep = "close" not in conn and (version != "HTTP/1.0" or "keep-alive" in conn)
        try:
            self._connect()
        except OSError as e:
            self._fail(502, f"the emulator at {self.p.target} isn't answering ({e})")
            self.p.record(req, None, started, f"upstream unreachable: {e}")
            return False
        sending = True
        try:
            self._send_up(head)
            send_body = True
            if (chunked or length) and "100-continue" in _get(headers, "expect").lower():
                send_body = self._await_continue()
            if send_body:
                req.body_size = self._relay_body(self.cr, self._send_up, chunked, length, body)
            sending = False
            req.body = bytes(body)
            resp, close_after = self._relay_response(method)
        except _Gone as g:
            req.body = bytes(body)
            if sending:
                req.body_size = max(req.body_size, self.moved)
            if g.side == "client":
                self.p.record(req, None, started, "the client closed the connection mid-request" if sending
                              else "the client closed the connection before the response")
            else:
                self._fail(502, "the emulator closed the connection")
                self.p.record(req, None, started, "the emulator closed the connection before answering")
            return False
        except _Partial as part:
            req.body = bytes(body)
            self.p.record(req, part.response, started, part.reason)
            return False
        self.p.record(req, resp, started)
        if resp.status == 101:
            assert self.ur is not None
            tunnel(self.cr, self.ur)
            return False
        if not send_body:
            return False  # the client may still send the body we didn't forward: start afresh
        return keep and not close_after

    def _await_continue(self) -> bool:
        """After sending a head with ``Expect: 100-continue``: True to send the body now; False if the emulator has
        already given its final answer (left in the buffer for ``_relay_response``)."""
        assert self.up is not None and self.ur is not None
        deadline = time.monotonic() + CONTINUE_WAIT
        while True:
            wait = deadline - time.monotonic()
            if not self.ur.buf and (wait <= 0 or not select.select([self.up], [], [], wait)[0]):
                return True
            head = self._response_head()
            status = int(head.split(b" ", 2)[1])
            if status == 100:
                self._send_client(head)
                return True
            if 100 < status < 200:
                self._send_client(head)
                continue
            self.ur.buf[:0] = head
            return False

    def _response_head(self) -> bytes:
        assert self.ur is not None
        try:
            head = self.ur.read_until(b"\r\n\r\n", MAX_HEAD)
        except TooLarge:
            raise _Gone("upstream") from None
        if head is None:
            raise _Gone("upstream")
        return head

    def _relay_body(self, src: Reader, send: Callable[[bytes], None], chunked: bool, length: int,
                    keep: bytearray, until_close: bool = False, side: str = "client") -> int:
        """Stream a message body from ``src`` through ``send``; returns its size (decoded, for chunked)."""
        def need(data: bytes | None) -> bytes:
            if not data:
                raise _Gone(side)
            return data

        def take(data: bytes) -> None:
            if len(keep) < MAX_BODY:
                keep.extend(data[: MAX_BODY - len(keep)])

        total = self.moved = 0
        if until_close:
            while True:
                data = src.read_some()
                if not data:
                    return total
                total += len(data)
                self.moved = total
                take(data)
                send(data)
        if not chunked:
            remaining = length
            while remaining:
                data = need(src.read_some(min(CHUNK, remaining)))
                remaining -= len(data)
                total += len(data)
                self.moved = total
                take(data)
                send(data)
            return total
        while True:
            try:
                line = need(src.read_until(b"\r\n", 4096))
            except TooLarge:
                raise _Gone(side) from None
            send(line)
            try:
                size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError:
                raise _Gone(side) from None
            if size == 0:
                while True:  # trailers, then the empty line
                    try:
                        trailer = need(src.read_until(b"\r\n", MAX_HEAD))
                    except TooLarge:
                        raise _Gone(side) from None
                    send(trailer)
                    if trailer == b"\r\n":
                        return total
            remaining = size
            while remaining:
                data = need(src.read_some(min(CHUNK, remaining)))
                remaining -= len(data)
                total += len(data)
                self.moved = total
                take(data)
                send(data)
            send(need(src.read_exact(2)))

    def _relay_response(self, method: str) -> tuple[Response, bool]:
        assert self.ur is not None
        while True:
            head = self._response_head()
            try:
                start, headers = _parse_head(head)
                status = int(start.split(" ", 2)[1])
            except (ValueError, IndexError):
                raise _Gone("upstream") from None
            if 100 <= status < 200 and status != 101:
                self._send_client(head)  # interim answers (100 Continue, 103 Early Hints) go straight through
                continue
            break
        rewritten = self._rewrite_location(start, headers)
        self._send_client(head if rewritten is None else rewritten)
        resp = Response(status, headers)
        keep = bytearray()
        if method == "HEAD" or status in (101, 204, 304):
            return resp, False
        try:
            chunked, length = _framing(headers)
        except ValueError:
            raise _Gone("upstream") from None
        until_close = not chunked and not _get(headers, "content-length")
        try:
            resp.body_size = self._relay_body(self.ur, self._send_client, chunked, length, keep, until_close,
                                              side="upstream")
        except _Gone as g:
            resp.body, resp.body_size = bytes(keep), self.moved
            raise _Partial(resp, "the emulator closed the connection mid-response" if g.side == "upstream"
                           else "the client closed the connection mid-response") from None
        resp.body = bytes(keep)
        return resp, until_close or "close" in _tokens(headers, "connection")

    def _rewrite_location(self, start: str, headers: list[tuple[str, str]]) -> bytes | None:
        """A ``Location`` pointing at the emulator itself (resumable uploads, redirects) points at the proxy instead.
        Returns the new head, or None to send the original bytes."""
        base = (self.p.target or "").rstrip("/")
        if not base or not any(k.lower() == "location" and v.startswith(base) for k, v in headers):
            return None
        lines = [start] + [f"{k}: {self.p.url + v[len(base):] if k.lower() == 'location' and v.startswith(base) else v}"
                           for k, v in headers]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


class _Partial(Exception):
    def __init__(self, response: Response, reason: str):
        self.response, self.reason = response, reason
