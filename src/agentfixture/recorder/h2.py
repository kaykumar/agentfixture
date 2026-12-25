"""Watching HTTP/2 without terminating it: frame splitting and an HPACK decoder (RFC 7540, RFC 7541).

gRPC clients (the Pub/Sub and Firestore client libraries, for example) talk to the emulators over cleartext
HTTP/2. The proxy relays those bytes untouched and only reads along: it decodes request and response header
blocks to learn each call's method (``:path``), HTTP status and ``grpc-status``, and counts DATA bytes.
Message bodies (protobuf) are not decoded.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

# RFC 7541 Appendix A.
STATIC_TABLE: tuple[tuple[str, str], ...] = (
    (":authority", ""), (":method", "GET"), (":method", "POST"), (":path", "/"), (":path", "/index.html"),
    (":scheme", "http"), (":scheme", "https"), (":status", "200"), (":status", "204"), (":status", "206"),
    (":status", "304"), (":status", "400"), (":status", "404"), (":status", "500"), ("accept-charset", ""),
    ("accept-encoding", "gzip, deflate"), ("accept-language", ""), ("accept-ranges", ""), ("accept", ""),
    ("access-control-allow-origin", ""), ("age", ""), ("allow", ""), ("authorization", ""), ("cache-control", ""),
    ("content-disposition", ""), ("content-encoding", ""), ("content-language", ""), ("content-length", ""),
    ("content-location", ""), ("content-range", ""), ("content-type", ""), ("cookie", ""), ("date", ""),
    ("etag", ""), ("expect", ""), ("expires", ""), ("from", ""), ("host", ""), ("if-match", ""),
    ("if-modified-since", ""), ("if-none-match", ""), ("if-range", ""), ("if-unmodified-since", ""),
    ("last-modified", ""), ("link", ""), ("location", ""), ("max-forwards", ""), ("proxy-authenticate", ""),
    ("proxy-authorization", ""), ("range", ""), ("referer", ""), ("refresh", ""), ("retry-after", ""),
    ("server", ""), ("set-cookie", ""), ("strict-transport-security", ""), ("transfer-encoding", ""),
    ("user-agent", ""), ("vary", ""), ("via", ""), ("www-authenticate", ""),
)

# RFC 7541 Appendix B: the code length of each symbol (0-255, then EOS). The code is canonical, so the lengths
# alone define it.
_LENGTHS = bytes.fromhex(
    "0d171c1c1c1c1c1c1c181e1c1c1e1c1c1c1c1c1c1c1c1e1c1c1c1c1c1c1c1c1c060a0a0c0d06080b0a0a080b080606060505050606"
    "060606060607080f060c0a0d06070707070707070707070707070707070707070707070807080d130d0e060f0506050605060606"
    "0507070606060506070605050607070707070f0b0e0d1c141614141616161716171717171718171818161718171717171516171617"
    "171816151416161717151716161815161717151516151716171714161616171616171a1a1413161716191a1a1a1b1b1a18191315"
    "1a1b1b1a1b1815151a1a1c1b1b1b14181415161515171616191918181a171a1b1a1a1b1b1b1b1b1c1b1b1b1b1b1a1e")


def _canonical() -> dict[int, tuple[int, int, list[int]]]:
    """length -> (first code of that length, how many codes, their symbols in order)."""
    order = sorted(range(257), key=lambda s: (_LENGTHS[s], s))
    table: dict[int, tuple[int, int, list[int]]] = {}
    code, prev = 0, _LENGTHS[order[0]]
    for i, sym in enumerate(order):
        n = _LENGTHS[sym]
        if i:
            code = (code + 1) << (n - prev)
        prev = n
        first, count, syms = table.get(n, (code, 0, []))
        table[n] = (first, count + 1, syms + [sym])
    return table


_HUFFMAN = _canonical()
EOS = 256


class HPACKError(ValueError):
    pass


def huffman_decode(data: bytes) -> bytes:
    out = bytearray()
    code = length = 0
    for byte in data:
        for bit in range(7, -1, -1):
            code = (code << 1) | ((byte >> bit) & 1)
            length += 1
            entry = _HUFFMAN.get(length)
            if entry is not None and 0 <= code - entry[0] < entry[1]:
                sym = entry[2][code - entry[0]]
                if sym == EOS:
                    raise HPACKError("EOS in a Huffman string")
                out.append(sym)
                code = length = 0
            elif length > 30:
                raise HPACKError("bad Huffman code")
    if length > 7 or code != (1 << length) - 1:  # padding must be the EOS prefix (all ones), under 8 bits
        raise HPACKError("bad Huffman padding")
    return bytes(out)


def _int(data: bytes, i: int, prefix: int) -> tuple[int, int]:
    mask = (1 << prefix) - 1
    value = data[i] & mask
    i += 1
    if value < mask:
        return value, i
    shift = 0
    while True:
        b = data[i]
        i += 1
        value += (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return value, i
        if shift > 28:
            raise HPACKError("integer too large")


def _str(data: bytes, i: int) -> tuple[str, int]:
    huff = data[i] & 0x80
    n, i = _int(data, i, 7)
    raw = data[i:i + n]
    if len(raw) < n:
        raise HPACKError("truncated string")
    return (huffman_decode(raw) if huff else raw).decode("utf-8", "replace"), i + n


class Decoder:
    """An HPACK decoder: one per direction of a connection, fed every header block in order."""

    def __init__(self, max_size: int = 4096):
        self.table: list[tuple[str, str]] = []  # newest first
        self.size = 0
        self.max_size = max_size

    def _entry(self, index: int) -> tuple[str, str]:
        if 1 <= index <= len(STATIC_TABLE):
            return STATIC_TABLE[index - 1]
        i = index - len(STATIC_TABLE) - 1
        if 0 <= i < len(self.table):
            return self.table[i]
        raise HPACKError(f"no table entry {index}")

    def _evict(self) -> None:
        while self.size > self.max_size and self.table:
            name, value = self.table.pop()
            self.size -= len(name.encode()) + len(value.encode()) + 32

    def _add(self, name: str, value: str) -> None:
        self.table.insert(0, (name, value))
        self.size += len(name.encode()) + len(value.encode()) + 32
        self._evict()

    def decode(self, data: bytes) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        i = 0
        try:
            while i < len(data):
                b = data[i]
                if b & 0x80:  # indexed
                    index, i = _int(data, i, 7)
                    out.append(self._entry(index))
                    continue
                if (b & 0xE0) == 0x20:  # dynamic table size update
                    self.max_size, i = _int(data, i, 5)
                    self._evict()
                    continue
                prefix = 6 if b & 0x40 else 4
                index, i = _int(data, i, prefix)
                if index:
                    name = self._entry(index)[0]
                else:
                    name, i = _str(data, i)
                value, i = _str(data, i)
                if b & 0x40:
                    self._add(name, value)
                out.append((name, value))
        except IndexError:
            raise HPACKError("truncated header block") from None
        return out


PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
DATA, HEADERS, RST_STREAM, CONTINUATION = 0x0, 0x1, 0x3, 0x9
END_STREAM, END_HEADERS, PADDED, PRIORITY = 0x1, 0x4, 0x8, 0x20
MAX_FRAME = 1 << 20  # frames other than DATA larger than this stop the watching (the bytes still flow)


class Frames:
    """Splits one direction's byte stream into frames. DATA payloads are counted, never kept."""

    def __init__(self, on_frame: Callable[[int, int, int, bytes], None], on_data: Callable[[int, int, bool], None],
                 preface: bool = False):
        self.on_frame, self.on_data = on_frame, on_data
        self.buf = bytearray()
        self.preface = len(PREFACE) if preface else 0
        self.skip = 0  # DATA payload bytes still to come
        self.skip_sid = 0
        self.skip_end = False
        self.dead = False

    def feed(self, data: bytes) -> None:
        if self.dead:
            return
        self.buf += data
        if self.preface:
            n = min(self.preface, len(self.buf))
            del self.buf[:n]
            self.preface -= n
        while True:
            if self.skip:
                n = min(self.skip, len(self.buf))
                if not n:
                    return
                del self.buf[:n]
                self.skip -= n
                self.on_data(self.skip_sid, n, self.skip_end and not self.skip)
                continue
            if len(self.buf) < 9:
                return
            length = int.from_bytes(self.buf[0:3], "big")
            ftype, flags = self.buf[3], self.buf[4]
            sid = int.from_bytes(self.buf[5:9], "big") & 0x7FFFFFFF
            if ftype == DATA:
                del self.buf[:9]
                if length == 0:
                    self.on_data(sid, 0, bool(flags & END_STREAM))
                    continue
                self.skip, self.skip_sid, self.skip_end = length, sid, bool(flags & END_STREAM)
                continue
            if length > MAX_FRAME:
                self.dead = True
                self.buf.clear()
                return
            if len(self.buf) < 9 + length:
                return
            payload = bytes(self.buf[9:9 + length])
            del self.buf[:9 + length]
            self.on_frame(ftype, flags, sid, payload)


class Session:
    """What one HTTP/2 connection is doing: open streams, their headers, sizes and outcome. Both directions'
    frame splitters feed it (from two threads). ``on_done(stream)`` is called when a stream ends."""

    def __init__(self, on_done: Callable[[dict[str, Any]], None], clock: Callable[[], float] = time.monotonic):
        self.on_done = on_done
        self.clock = clock
        self.lock = threading.Lock()
        self.streams: dict[int, dict[str, Any]] = {}
        self.decoders = {"client": Decoder(), "server": Decoder()}
        self.pending: dict[str, tuple[int, int, bytearray] | None] = {"client": None, "server": None}
        self.broken = False  # a header block couldn't be decoded: later ones can't be trusted either
        self.client = Frames(lambda *f: self.frame("client", *f), lambda *d: self.data("client", *d), preface=True)
        self.server = Frames(lambda *f: self.frame("server", *f), lambda *d: self.data("server", *d))

    def frame(self, side: str, ftype: int, flags: int, sid: int, payload: bytes) -> None:
        if ftype == HEADERS:
            start, end = 0, len(payload)
            if flags & PADDED and payload:
                end -= payload[0]
                start = 1
            if flags & PRIORITY:
                start += 5
            block = bytearray(payload[start:max(start, end)])
            if flags & END_HEADERS:
                self.headers(side, sid, flags, bytes(block))
            else:
                self.pending[side] = (sid, flags, block)
        elif ftype == CONTINUATION:
            pend = self.pending[side]
            if pend is not None and pend[0] == sid:
                pend[2].extend(payload)
                if flags & END_HEADERS:
                    self.pending[side] = None
                    self.headers(side, sid, pend[1], bytes(pend[2]))
        elif ftype == RST_STREAM and sid:
            code = int.from_bytes(payload[:4], "big") if len(payload) >= 4 else 0
            with self.lock:
                stream = self.streams.pop(sid, None)
            if stream is not None:
                stream["reset"] = code
                self.on_done(stream)

    def headers(self, side: str, sid: int, flags: int, block: bytes) -> None:
        fields: list[tuple[str, str]] = []
        if not self.broken:
            try:
                fields = self.decoders[side].decode(block)
            except HPACKError:
                self.broken = True
        done = None
        with self.lock:
            stream = self.streams.get(sid)
            if side == "client":
                if stream is None:
                    stream = self.streams[sid] = {"id": sid, "start": self.clock(), "headers": fields, "sent": 0,
                                                  "received": 0, "response": []}
            elif stream is not None:
                stream["response"].extend(fields)
                if flags & END_STREAM:
                    done = self.streams.pop(sid)
        if done is not None:
            self.on_done(done)

    def data(self, side: str, sid: int, n: int, end: bool) -> None:
        done = None
        with self.lock:
            stream = self.streams.get(sid)
            if stream is None:
                return
            stream["sent" if side == "client" else "received"] += n
            if side == "server" and end:
                done = self.streams.pop(sid)
        if done is not None:
            self.on_done(done)

    def close(self) -> None:
        """The connection ended: report the streams that never finished."""
        with self.lock:
            left, self.streams = list(self.streams.values()), {}
        for stream in left:
            stream["unfinished"] = True
            self.on_done(stream)
