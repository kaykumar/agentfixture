"""The Postgres recording proxy: a TCP pass-through that reads the wire protocol along the way and logs the SQL.

* ``SSLRequest`` and ``GSSENCRequest`` are declined with ``N``, so clients carry on in plain text (libpq's default
  ``sslmode=prefer`` does; ``sslmode=require`` fails, as it would against a server without TLS).
* The startup message gives the user and database. Passwords (``PasswordMessage`` and SASL) are never read.
* Simple queries (``Q``) and the extended protocol (``Parse``/``Bind``/``Execute``, named or unnamed, with or
  without pipelining) are logged per round trip: everything up to the server's ``ReadyForQuery``, with the
  command tags (``INSERT 0 3``), the number of rows returned and the first error.
* Messages are split as they stream past; big ones (``COPY`` data, wide rows) are counted, not kept.
"""

from __future__ import annotations

import socket
import threading
import time
from collections import deque
from typing import Any, Callable

from ._net import Address, Listener, Reader, close, connect, tunnel
from .httpproxy import Call, Sink
from .summaries import redact_text

SSL_REQUEST, GSSENC_REQUEST, CANCEL_REQUEST, PROTOCOL_3 = 80877103, 80877104, 80877102, 196608
MAX_KEEP = 65536  # bytes of a message kept (SQL text beyond this is cut)
MAX_SQL = 2000  # characters of SQL in the log
_READ_TAGS = ("SELECT", "SHOW", "EXPLAIN", "VALUES", "TABLE", "FETCH", "MOVE", "BEGIN", "START", "COMMIT", "END",
              "ROLLBACK", "SAVEPOINT", "RELEASE", "SET", "RESET", "DISCARD", "DEALLOCATE", "PREPARE", "DECLARE",
              "CLOSE", "LISTEN", "UNLISTEN", "NOTIFY", "LOCK", "CHECKPOINT")
_COUNTED = ("INSERT", "UPDATE", "DELETE", "MERGE")


def mutating_tag(tag: str, sql: str = "") -> bool:
    """Whether a command tag means data or schema changed (``UPDATE 0`` and ``SELECT 5`` don't)."""
    words = tag.split()
    if not words:
        return False
    if words[0] in _COUNTED:
        return words[-1] != "0"
    if words[0] == "COPY":
        return " FROM " in f" {sql.upper()} "
    return words[0] not in _READ_TAGS


def _cstr(data: bytes, i: int = 0) -> tuple[str, int]:
    end = data.find(b"\0", i)
    if end < 0:
        end = len(data)
    return data[i:end].decode("utf-8", "replace"), end + 1


class Messages:
    """Splits a stream of typed protocol messages. Payloads of the types in ``keep`` are kept (up to MAX_KEEP);
    the rest are counted and dropped as they pass."""

    def __init__(self, on_message: Callable[[str, bytes], None], keep: str):
        self.on_message = on_message
        self.keep = keep
        self.buf = bytearray()
        self.type = ""
        self.remaining: int | None = None
        self.kept = bytearray()
        self.dead = False

    def feed(self, data: bytes) -> None:
        if self.dead:
            return
        self.buf += data
        while True:
            if self.remaining is None:
                if len(self.buf) < 5:
                    return
                self.type = chr(self.buf[0])
                n = int.from_bytes(self.buf[1:5], "big") - 4
                del self.buf[:5]
                if n < 0:
                    self.dead = True
                    return
                self.remaining, self.kept = n, bytearray()
            take = min(self.remaining, len(self.buf))
            if self.type in self.keep and len(self.kept) < MAX_KEEP:
                self.kept += self.buf[:min(take, MAX_KEEP - len(self.kept))]
            del self.buf[:take]
            self.remaining -= take
            if self.remaining:
                return
            self.remaining = None
            self.on_message(self.type, bytes(self.kept))


class _Cycle:
    __slots__ = ("sql", "tags", "error", "rows", "start", "simple")

    def __init__(self, simple: bool = False):
        self.sql: list[str] = []
        self.tags: list[str] = []
        self.error: str | None = None
        self.rows = 0
        self.start = time.monotonic()
        self.simple = simple


class Session:
    """One client connection's protocol state, fed by both directions."""

    def __init__(self, sink: Sink, user: str = "", database: str = ""):
        self.sink = sink
        self.user, self.database = user, database
        self.lock = threading.Lock()
        self.statements: dict[str, str] = {}
        self.portals: dict[str, str] = {}
        self.open: _Cycle | None = None
        self.pending: deque[_Cycle] = deque()
        self.client = Messages(self.from_client, keep="QPBECS")
        self.server = Messages(self.from_server, keep="CEZ")

    def _cycle(self) -> _Cycle:
        if self.open is None:
            self.open = _Cycle()
        return self.open

    def from_client(self, kind: str, data: bytes) -> None:
        with self.lock:
            if kind == "Q":
                if self.open is not None and self.open.sql:
                    self.pending.append(self.open)
                    self.open = None
                c = _Cycle(simple=True)
                c.sql.append(_cstr(data)[0])
                self.pending.append(c)
            elif kind == "P":
                name, i = _cstr(data)
                self.statements[name] = _cstr(data, i)[0]
                self._cycle()
            elif kind == "B":
                portal, i = _cstr(data)
                self.portals[portal] = self.statements.get(_cstr(data, i)[0], "")
                self._cycle()
            elif kind == "E":
                self._cycle().sql.append(self.portals.get(_cstr(data)[0], ""))
            elif kind == "C" and data:
                (self.statements if data[:1] == b"S" else self.portals).pop(_cstr(data, 1)[0], None)
            elif kind == "S":
                self.pending.append(self.open or _Cycle())
                self.open = None

    def from_server(self, kind: str, data: bytes) -> None:
        done = None
        with self.lock:
            target = self.pending[0] if self.pending else self.open
            if kind == "Z":
                if self.pending:
                    done = self.pending.popleft()
            elif target is None:
                return
            elif kind == "C":
                target.tags.append(_cstr(data)[0])
            elif kind == "D":
                target.rows += 1
            elif kind == "E" and target.error is None:
                fields: dict[str, str] = {}
                i = 0
                while i < len(data) and data[i]:
                    key = chr(data[i])
                    fields[key], i = _cstr(data, i + 1)
                target.error = ": ".join(x for x in (fields.get("C"), fields.get("M")) if x) or "error"
        if done is not None and done.sql:
            self.log(done)

    def log(self, c: _Cycle) -> None:
        statements = list(dict.fromkeys(s for s in c.sql if s))
        sql = redact_text(";\n".join(statements))
        if len(sql) > MAX_SQL:
            sql = sql[: MAX_SQL - 1] + "…"
        first_sql = statements[0] if statements else ""
        changed = [t for t in c.tags if mutating_tag(t, first_sql)]
        verb = (changed or c.tags or [first_sql.lstrip("( \n\t")])[0].split(None, 1)
        args: dict[str, Any] = {"sql": sql, "protocol": "simple" if c.simple else "extended"}
        if len(c.sql) > 1:
            args["statements"] = len(c.sql)
        if self.database:
            args["database"] = self.database
        if self.user:
            args["user"] = self.user
        result = {"commands": c.tags, "rows": c.rows, "duration_ms": round((time.monotonic() - c.start) * 1000, 1)}
        try:
            self.sink(Call("postgres", (verb[0] if verb else "query").upper(), bool(changed) and c.error is None,
                           args, result, c.error))
        except Exception:
            pass


class PostgresProxy(Listener):
    """Forwards Postgres connections from ``127.0.0.1:<port>`` to ``target`` (``(host, port)`` or a Unix socket
    path) and logs every statement agent code runs."""

    def __init__(self, target: Address, sink: Sink, *, host: str = "127.0.0.1", port: int = 0):
        super().__init__(host, port)
        self.target = target
        self.sink = sink

    def handle(self, client: socket.socket) -> None:
        cr = Reader(client)
        while True:
            head = cr.read_exact(8)
            if head is None:
                return
            length, code = int.from_bytes(head[:4], "big"), int.from_bytes(head[4:], "big")
            if code in (SSL_REQUEST, GSSENC_REQUEST) and length == 8:
                client.sendall(b"N")  # no TLS here: the client goes on in plain text (or gives up if it requires TLS)
                continue
            break
        if not 8 <= length <= 10000:
            return
        rest = cr.read_exact(length - 8)
        if rest is None:
            return
        params: dict[str, str] = {}
        if code == PROTOCOL_3:
            i = 0
            while i < len(rest) and rest[i]:
                key, i = _cstr(rest, i)
                params[key], i = _cstr(rest, i)
        try:
            up = connect(self.target)
        except OSError as e:
            self.sink(Call("postgres", "CONNECT", False, {"user": params.get("user", ""),
                                                           "database": params.get("database", "")},
                           {"duration_ms": 0.0}, f"upstream unreachable: {e}"))
            return
        self.track(up)
        try:
            up.sendall(head + rest)
            if code != PROTOCOL_3:  # CancelRequest, or a protocol we don't read: pass it through untouched
                tunnel(cr, Reader(up))
                return
            session = Session(self.sink, params.get("user", ""), params.get("database", params.get("user", "")))
            tunnel(cr, Reader(up), session.client.feed, session.server.feed)
        finally:
            self.untrack(up)
            close(up)
