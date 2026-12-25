"""Sockets for the recording proxies: a listener that serves each connection in a thread, buffered reads, and a
two-way pipe that lets observers watch the bytes without holding them back."""

from __future__ import annotations

import socket
import threading
from typing import Callable, Union

CHUNK = 65536
Address = Union[tuple[str, int], str]  # (host, port), or the path of a Unix socket


class TooLarge(Exception):
    """A request or response head grew past its limit."""


def connect(address: Address, timeout: float = 10.0) -> socket.socket:
    """A connected socket to ``address``, blocking with no timeout once connected (long polls must not time out)."""
    if isinstance(address, str):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(address)
        except OSError:
            s.close()
            raise
    else:
        s = socket.create_connection(address, timeout=timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.settimeout(None)
    return s


def close(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class Reader:
    """Buffered reads from a socket. Every read returns what arrived; nothing is held back once asked for."""

    def __init__(self, sock: socket.socket, initial: bytes = b""):
        self.sock = sock
        self.buf = bytearray(initial)
        self.eof = False

    def fill(self) -> bool:
        if self.eof:
            return False
        try:
            data = self.sock.recv(CHUNK)
        except OSError:
            data = b""
        if not data:
            self.eof = True
            return False
        self.buf += data
        return True

    def read_until(self, sep: bytes, limit: int) -> bytes | None:
        """Bytes up to and including ``sep``; None if the stream ended first. Raises TooLarge past ``limit``."""
        start = 0
        while True:
            i = self.buf.find(sep, start)
            if i >= 0:
                end = i + len(sep)
                if end > limit:
                    raise TooLarge()
                out = bytes(self.buf[:end])
                del self.buf[:end]
                return out
            if len(self.buf) > limit:
                raise TooLarge()
            start = max(0, len(self.buf) - len(sep) + 1)
            if not self.fill():
                return None

    def read_some(self, n: int = CHUNK) -> bytes:
        """Up to ``n`` bytes (what's buffered, else one receive); b"" once the stream has ended."""
        if not self.buf and not self.fill():
            return b""
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read_exact(self, n: int) -> bytes | None:
        while len(self.buf) < n:
            if not self.fill():
                return None
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def pump(src: Reader, dst: socket.socket, observe: Callable[[bytes], None] | None = None) -> None:
    """Copy ``src`` to ``dst`` until ``src`` ends, showing every piece to ``observe`` first. A broken observer
    stops observing, never the copy. Half-closes ``dst`` at the end so its peer sees the end of the stream."""
    data = src.take()
    try:
        while True:
            if data:
                if observe is not None:
                    try:
                        observe(data)
                    except Exception:
                        observe = None
                dst.sendall(data)
            data = src.read_some()
            if not data:
                break
    except OSError:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def tunnel(a: Reader, b: Reader, observe_ab: Callable[[bytes], None] | None = None,
           observe_ba: Callable[[bytes], None] | None = None) -> None:
    """Copy both ways between two connections until both directions have ended."""
    t = threading.Thread(target=pump, args=(b, a.sock, observe_ba), daemon=True)
    t.start()
    pump(a, b.sock, observe_ab)
    t.join()


class Listener:
    """Accepts connections on 127.0.0.1 and serves each in a daemon thread (``handle``). ``stop()`` closes the
    listening socket and every open connection, which ends their threads."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self._sock = socket.create_server((host, port))
        self._sock.settimeout(0.2)  # so the accept loop notices stop()
        self.host = host
        self.port = int(self._sock.getsockname()[1])
        self._open: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def start(self) -> "Listener":
        if self._thread is None:
            self._thread = threading.Thread(target=self._accept, name=f"agentfixture-recorder-{self.port}", daemon=True)
            self._thread.start()
        return self

    def _accept(self) -> None:
        while not self._stopped.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.settimeout(None)
            try:
                self.track(client)
            except OSError:  # stopping
                break
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        try:
            self.handle(client)
        except Exception:  # a connection that breaks in an unexpected way must not take the proxy down
            pass
        finally:
            self.untrack(client)
            close(client)

    def handle(self, client: socket.socket) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def track(self, sock: socket.socket) -> None:
        with self._lock:
            if self._stopped.is_set():
                close(sock)
                raise OSError("the proxy is stopping")
            self._open.add(sock)

    def untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._open.discard(sock)

    @property
    def running(self) -> bool:
        return self._thread is not None and not self._stopped.is_set()

    def stop(self) -> None:
        self._stopped.set()
        self._sock.close()
        with self._lock:
            socks, self._open = list(self._open), set()
        for s in socks:
            close(s)
        if self._thread is not None:
            self._thread.join(timeout=5)
