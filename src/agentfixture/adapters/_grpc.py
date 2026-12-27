"""A small gRPC client over cleartext HTTP/2, and the protobuf wire format, with the standard library only.

Some emulators speak nothing but gRPC (the Bigtable emulator). Adapters still talk to them without the
``grpcio`` and ``protobuf`` packages: messages are built and read field by field (``message()``, ``parse()``)
and each call opens one HTTP/2 connection, sends one request and reads the response messages until the
trailers (unary and server-streaming calls). Header blocks are written as plain literals and read with the
recording proxy's HPACK decoder. No TLS, no compression: emulators don't need either.
"""

from __future__ import annotations

import socket
import struct
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import unquote

from ..recorder.h2 import PREFACE, Decoder, HPACKError
from ._cloud import GRPC_STATUS
from .runtime import ServiceError

# -- protobuf wire format --------------------------------------------------------------------------------------

VARINT, I64, LEN, I32 = 0, 1, 2, 5


class Msg(bytes):
    """An encoded message used as a field: always written, even when empty (``DeleteFromRow {}``)."""


def varint(n: int) -> bytes:
    n &= (1 << 64) - 1  # negative int64 values are ten bytes, two's complement
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field(num: int, value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (list, tuple)):
        return b"".join(_field(num, v) for v in value)
    if isinstance(value, Msg):
        return varint(num << 3 | LEN) + varint(len(value)) + value
    if isinstance(value, bool):
        return varint(num << 3 | VARINT) + b"\x01" if value else b""
    if isinstance(value, int):
        return varint(num << 3 | VARINT) + varint(value) if value else b""
    if isinstance(value, str):
        value = value.encode("utf-8")
    if isinstance(value, (bytes, bytearray)):
        return varint(num << 3 | LEN) + varint(len(value)) + bytes(value) if value else b""
    raise TypeError(f"can't encode {type(value).__name__} as a protobuf field")


def message(*fields: tuple[int, Any]) -> Msg:
    """An encoded message from ``(field number, value)`` pairs. Ints and bools are varints, str and bytes are
    length-delimited, ``Msg`` values are nested messages and lists repeat the field. Defaults (0, "", False,
    None) are left out, as proto3 does."""
    return Msg(b"".join(_field(n, v) for n, v in fields))


def _read_varint(data: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        if i >= len(data):
            raise ValueError("truncated varint")
        b = data[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def parse(data: bytes) -> dict[int, list[Any]]:
    """A message's fields: number -> values in order (ints for varints, bytes for everything else)."""
    out: dict[int, list[Any]] = {}
    i = 0
    while i < len(data):
        key, i = _read_varint(data, i)
        num, wire = key >> 3, key & 7
        value: Any
        if wire == VARINT:
            value, i = _read_varint(data, i)
        elif wire == LEN:
            n, i = _read_varint(data, i)
            value, i = bytes(data[i:i + n]), i + n
            if i > len(data):
                raise ValueError("truncated field")
        elif wire == I64:
            value, i = bytes(data[i:i + 8]), i + 8
        elif wire == I32:
            value, i = bytes(data[i:i + 4]), i + 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        out.setdefault(num, []).append(value)
    return out


def first(fields: Mapping[int, list[Any]], num: int, default: Any = None) -> Any:
    """The last value of a singular field (protobuf's rule when a field repeats), or ``default``."""
    values = fields.get(num)
    return values[-1] if values else default


def signed(n: int) -> int:
    """A varint read back as int64."""
    return n - (1 << 64) if n >= 1 << 63 else n


# -- HTTP/2 framing ----------------------------------------------------------------------------------------------

DATA, HEADERS, RST_STREAM, SETTINGS, PING, GOAWAY, WINDOW_UPDATE, CONTINUATION = 0, 1, 3, 4, 6, 7, 8, 9
END_STREAM, ACK, END_HEADERS, PADDED, PRIORITY = 0x1, 0x1, 0x4, 0x8, 0x20
MAX_WINDOW = (1 << 31) - 1
GRPC_CODES = {0: "OK", **GRPC_STATUS}


def frame(ftype: int, flags: int, sid: int, payload: bytes = b"") -> bytes:
    return len(payload).to_bytes(3, "big") + bytes([ftype, flags]) + (sid & MAX_WINDOW).to_bytes(4, "big") + payload


def _hpack_int(value: int, prefix: int, first_bits: int = 0) -> bytes:
    mask = (1 << prefix) - 1
    if value < mask:
        return bytes([first_bits | value])
    out = bytearray([first_bits | mask])
    value -= mask
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def encode_headers(headers: Iterable[tuple[str, str]]) -> bytes:
    """A header block of literals without indexing (no Huffman, no dynamic table): valid for any decoder."""
    out = bytearray()
    for name, value in headers:
        n, v = name.encode(), value.encode()
        out += b"\x00" + _hpack_int(len(n), 7) + n + _hpack_int(len(v), 7) + v
    return bytes(out)


def grpc_message(payload: bytes) -> bytes:
    """One length-prefixed gRPC message (uncompressed)."""
    return b"\x00" + struct.pack(">I", len(payload)) + payload


class GrpcError(Exception):
    """A call that ended with a non-OK gRPC status (``code`` is the number, ``status`` its name)."""

    def __init__(self, code: int, message: str):
        self.code = code
        self.status = GRPC_CODES.get(code, str(code))
        self.message = message
        super().__init__(f"{self.status}: {message}" if message else self.status)


class _Call:
    """One call on its own connection (stream 1)."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = bytearray()
        self.decoder = Decoder()
        self.conn_window = self.stream_window = 65535  # how much we may still send
        self.max_frame = 16384
        self.initial_window = 65535
        self.headers: list[tuple[str, str]] | None = None
        self.trailers: list[tuple[str, str]] = []
        self.body = bytearray()
        self.done = False
        self._block = bytearray()
        self._block_end = False

    def _recv(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ServiceError("the gRPC server closed the connection")
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def _read_frame(self) -> None:
        head = self._recv(9)
        length = int.from_bytes(head[:3], "big")
        ftype, flags, sid = head[3], head[4], int.from_bytes(head[5:9], "big") & MAX_WINDOW
        payload = self._recv(length)
        if ftype in (DATA, HEADERS) and flags & PADDED and payload:
            pad = payload[0]
            payload = payload[1:len(payload) - pad]
        if ftype == SETTINGS and not flags & ACK:
            for i in range(0, len(payload) - 5, 6):
                ident, value = struct.unpack(">HI", payload[i:i + 6])
                if ident == 0x4:  # INITIAL_WINDOW_SIZE: applies to open streams too
                    self.stream_window += value - self.initial_window
                    self.initial_window = value
                elif ident == 0x5:
                    self.max_frame = value
            self.sock.sendall(frame(SETTINGS, ACK, 0))
        elif ftype == PING and not flags & ACK:
            self.sock.sendall(frame(PING, ACK, 0, payload))
        elif ftype == WINDOW_UPDATE:
            inc = int.from_bytes(payload[:4], "big") & MAX_WINDOW
            if sid == 0:
                self.conn_window += inc
            elif sid == 1:
                self.stream_window += inc
        elif ftype == GOAWAY and not self.done:
            code = int.from_bytes(payload[4:8], "big") if len(payload) >= 8 else 0
            raise GrpcError(14, f"the server closed the connection (HTTP/2 GOAWAY, error {code})")
        elif ftype == RST_STREAM and sid == 1:
            raise GrpcError(13, f"the server reset the stream (HTTP/2 error {int.from_bytes(payload[:4], 'big')})")
        elif sid == 1 and ftype in (HEADERS, CONTINUATION):
            if ftype == HEADERS:
                if flags & PRIORITY:
                    payload = payload[5:]
                self._block, self._block_end = bytearray(payload), bool(flags & END_STREAM)
            else:
                self._block += payload
            if flags & END_HEADERS:
                try:
                    block = self.decoder.decode(bytes(self._block))
                except HPACKError as e:
                    raise GrpcError(13, f"unreadable response headers: {e}") from None
                if self.headers is None:
                    self.headers = block
                else:
                    self.trailers = block
                self.done = self.done or self._block_end
        elif sid == 1 and ftype == DATA:
            self.body += payload
            self.done = self.done or bool(flags & END_STREAM)

    def run(self, authority: str, path: str, request: bytes, metadata: Sequence[tuple[str, str]],
            timeout: float) -> list[bytes]:
        settings = struct.pack(">HIHI", 0x2, 0, 0x4, MAX_WINDOW)  # no push; a window big enough to never fill
        self.sock.sendall(PREFACE + frame(SETTINGS, 0, 0, settings)
                          + frame(WINDOW_UPDATE, 0, 0, (MAX_WINDOW - 65535).to_bytes(4, "big")))
        block = encode_headers([(":method", "POST"), (":scheme", "http"), (":path", path), (":authority", authority),
                                ("content-type", "application/grpc"), ("te", "trailers"),
                                ("grpc-timeout", f"{max(1, int(timeout * 1000))}m"), *metadata])
        self.sock.sendall(frame(HEADERS, END_HEADERS, 1, block))
        body = grpc_message(request)
        sent = 0
        while sent < len(body):
            n = min(len(body) - sent, self.conn_window, self.stream_window, self.max_frame)
            if n <= 0:  # wait for the server to open its window
                self._read_frame()
                continue
            last = sent + n == len(body)
            self.sock.sendall(frame(DATA, END_STREAM if last else 0, 1, body[sent:sent + n]))
            sent += n
            self.conn_window -= n
            self.stream_window -= n
        while not self.done:
            self._read_frame()
        return self._result()

    def _result(self) -> list[bytes]:
        head = dict(self.headers or [])
        meta = {**head, **dict(self.trailers)}
        status = head.get(":status", "")
        if status != "200":
            raise GrpcError(2 if status != "404" else 12, f"HTTP {status or '?'} from the gRPC server")
        if "grpc-status" not in meta:
            raise GrpcError(13, "the response ended without a gRPC status")
        code = int(meta["grpc-status"])
        if code:
            raise GrpcError(code, unquote(meta.get("grpc-message", "")))
        out, i, body = [], 0, bytes(self.body)
        while i + 5 <= len(body):
            compressed, n = body[i], struct.unpack(">I", body[i + 1:i + 5])[0]
            if compressed:
                raise GrpcError(13, "the server sent a compressed message")
            out.append(body[i + 5:i + 5 + n])
            i += 5 + n
        return out


def call(address: str, path: str, request: bytes = b"", *, timeout: float = 15.0,
         metadata: Sequence[tuple[str, str]] = ()) -> list[bytes]:
    """Call ``path`` (``/package.Service/Method``) on ``address`` (``host:port``) with one request message and
    return the response messages (one for unary calls, any number for server streaming). A non-OK status raises
    ``GrpcError``; a server that isn't there raises ``ServiceError``."""
    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout) as sock:
            return _Call(sock).run(address, path, request, metadata, timeout)
    except OSError as e:  # refused, reset, timed out
        raise ServiceError(f"The gRPC emulator at {address} didn't answer: {e}") from None


__all__ = ["GrpcError", "Msg", "call", "encode_headers", "first", "frame", "grpc_message", "message", "parse",
           "signed", "varint"]
