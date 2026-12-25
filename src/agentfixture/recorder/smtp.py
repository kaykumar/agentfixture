"""The SMTP recording proxy: a TCP pass-through that logs each mail transaction's envelope and subject.

It follows the conversation from both sides: ``MAIL FROM``/``RCPT TO`` (with pipelining), ``DATA`` (until the
lone dot) and ``BDAT`` chunks, and pairs every reply with its command. A transaction is logged when the server
answers the end of the message, with the sender, accepted (and rejected) recipients, the ``Subject`` header, the
size and the server's reply. ``AUTH`` exchanges are never logged. After ``STARTTLS`` the rest of the connection
is encrypted, so it is relayed but not read.
"""

from __future__ import annotations

import re
import socket
import threading
import time
from collections import deque
from email.header import decode_header, make_header
from email.parser import HeaderParser
from typing import Any

from ._net import Address, Listener, Reader, close, connect, tunnel
from .httpproxy import Call, Sink

MAX_LINE = 8192
MAX_HEADERS = 32768  # bytes of the message head kept, to read the Subject
_ADDR = re.compile(r"^(?:MAIL\s+FROM|RCPT\s+TO)\s*:\s*<?([^>\s]*)>?", re.I)


def _subject(head: bytes) -> str:
    text = head.decode("utf-8", "replace")
    raw = HeaderParser().parsestr(text, headersonly=True).get("Subject", "") or ""
    try:
        return str(make_header(decode_header(raw)))[:300]
    except Exception:
        return raw[:300]


class Session:
    """One SMTP connection, fed by both directions (client lines and server replies)."""

    def __init__(self, sink: Sink):
        self.sink = sink
        self.lock = threading.Lock()
        self.expect: deque[tuple[str, Any]] = deque([("GREETING", None)])
        self.mode = "command"  # command | data | bdat | auth | tls
        self.cbuf = bytearray()
        self.sbuf = bytearray()
        self.reply: list[str] = []
        self.bdat_left = 0
        self.tail = b""
        self._reset()

    def _reset(self) -> None:
        self.sender: str | None = None
        self.to: list[str] = []
        self.rejected: list[str] = []
        self.head = bytearray()
        self.head_done = False
        self.size = 0
        self.start: float | None = None

    # -- client -> server -----------------------------------------------------------------------------------------
    def client(self, data: bytes) -> None:
        with self.lock:
            self.cbuf += data
            while self.cbuf and self.mode != "tls":
                if self.mode == "data":
                    if not self._data():
                        return
                elif self.mode == "bdat":
                    n = min(self.bdat_left, len(self.cbuf))
                    self._body(bytes(self.cbuf[:n]))
                    del self.cbuf[:n]
                    self.bdat_left -= n
                    if self.bdat_left:
                        return
                    self.mode = "command"
                else:
                    i = self.cbuf.find(b"\r\n")
                    if i < 0:
                        if len(self.cbuf) > MAX_LINE:
                            self.cbuf.clear()
                        return
                    line = bytes(self.cbuf[:i]).decode("utf-8", "replace")
                    del self.cbuf[:i + 2]
                    self._command(line)

    def _command(self, line: str) -> None:
        if self.mode == "auth":  # a SASL response line: never looked at
            self.mode = "command"
            self.expect.append(("AUTH", None))
            return
        verb = line.split(" ", 1)[0].upper()
        if verb == "MAIL":
            m = _ADDR.match(line)
            self._reset()
            self.start = time.monotonic()
            self.sender = m.group(1) if m else ""
            self.expect.append(("MAIL", None))
        elif verb == "RCPT":
            m = _ADDR.match(line)
            self.expect.append(("RCPT", m.group(1) if m else ""))
        elif verb == "BDAT":
            parts = line.split()
            try:
                self.bdat_left = int(parts[1])
            except (IndexError, ValueError):
                self.bdat_left = 0
            last = len(parts) > 2 and parts[2].upper() == "LAST"
            self.expect.append(("BDAT", last))
            if self.bdat_left:
                self.mode = "bdat"
        else:
            self.expect.append((verb, None))

    def _body(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if not self.head_done and len(self.head) < MAX_HEADERS:
            self.head += chunk[: MAX_HEADERS - len(self.head)]
            if b"\r\n\r\n" in self.head or b"\n\n" in self.head:
                self.head_done = True

    def _data(self) -> bool:
        """Consume message data up to the lone dot. False if more bytes are needed."""
        window = self.tail + bytes(self.cbuf)
        i = window.find(b"\r\n.\r\n")
        if i < 0:  # keep the last 4 bytes back: they may be the start of the terminator
            if len(self.cbuf) > 4:
                chunk = bytes(self.cbuf[:-4])
                self._body(chunk)
                self.tail = (self.tail + chunk)[-4:]
                del self.cbuf[:-4]
            return False
        end = i + 5 - len(self.tail)  # bytes of cbuf up to and including the terminator
        self._body(bytes(self.cbuf[: max(0, i + 2 - len(self.tail))]))
        del self.cbuf[:end]
        self.tail = b""
        self.mode = "command"
        self.expect.append(("EOD", None))
        return True

    # -- server -> client -----------------------------------------------------------------------------------------
    def server(self, data: bytes) -> None:
        done: list[Call] = []
        with self.lock:
            if self.mode == "tls":
                return
            self.sbuf += data
            while True:
                i = self.sbuf.find(b"\r\n")
                if i < 0:
                    if len(self.sbuf) > MAX_LINE:
                        self.sbuf.clear()
                    break
                line = bytes(self.sbuf[:i]).decode("utf-8", "replace")
                del self.sbuf[:i + 2]
                self.reply.append(line)
                if len(line) >= 4 and line[3] == "-":
                    continue
                reply, self.reply = self.reply, []
                code = int(line[:3]) if line[:3].isdigit() else 0
                call = self._answer(code, " ".join(r[4:] for r in reply).strip(), line)
                if call is not None:
                    done.append(call)
                if self.mode == "tls":
                    break
        for call in done:
            try:
                self.sink(call)
            except Exception:
                pass

    def _answer(self, code: int, text: str, last: str) -> Call | None:
        cmd, arg = self.expect.popleft() if self.expect else ("?", None)
        if cmd == "MAIL" and code >= 400:
            return self._call(code, last, failed=True)
        if cmd == "RCPT":
            (self.to if 200 <= code < 400 else self.rejected).append(arg)
        elif cmd == "DATA":
            if code == 354:
                self.mode = "data"
                self.tail = b"\r\n"  # the DATA line's CRLF: a message may start with the lone dot
            elif self.sender is not None:
                return self._call(code, last, failed=True)
        elif cmd == "EOD" or (cmd == "BDAT" and (arg or code >= 400)):
            if self.sender is not None:  # (a stray BDAT outside a transaction is just refused)
                return self._call(code, last, failed=code >= 400)
        elif cmd == "RSET":
            self._reset()
        elif cmd == "AUTH" and code == 334:
            self.mode = "auth"
        elif cmd == "STARTTLS" and code == 220:
            self.mode = "tls"
            return Call("smtp", "starttls", False, {"note": "encrypted from here on, so not recorded"},
                        {"status": code})
        return None

    def _call(self, code: int, reply: str, failed: bool) -> Call:
        args: dict[str, Any] = {"sender": self.sender or "", "to": list(self.to)}
        if self.rejected:
            args["rejected"] = list(self.rejected)
        if self.head:
            args["subject"] = _subject(bytes(self.head))
        args["bytes"] = self.size
        result = {"status": code, "reply": reply[:200],
                  "duration_ms": round((time.monotonic() - (self.start or time.monotonic())) * 1000, 1)}
        error = f"SMTP {reply[:200]}" if failed or code >= 400 else None
        call = Call("smtp", "send", error is None, args, result, error)
        self._reset()
        return call


class SMTPProxy(Listener):
    """Forwards SMTP from ``127.0.0.1:<port>`` to ``target`` and logs each message sent."""

    def __init__(self, target: Address, sink: Sink, *, host: str = "127.0.0.1", port: int = 0):
        super().__init__(host, port)
        self.target = target
        self.sink = sink

    def handle(self, client: socket.socket) -> None:
        try:
            up = connect(self.target)
        except OSError as e:
            try:
                client.sendall(b"421 agentfixture recording proxy: the mail server isn't answering\r\n")
            except OSError:
                pass
            self.sink(Call("smtp", "connect", False, {}, {"status": 421}, f"upstream unreachable: {e}"))
            return
        self.track(up)
        session = Session(self.sink)
        try:
            tunnel(Reader(client), Reader(up), session.client, session.server)
        finally:
            self.untrack(up)
            close(up)
