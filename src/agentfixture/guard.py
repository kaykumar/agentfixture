"""The safety net: block outbound network traffic and spot production credentials.

``EgressGuard`` patches the socket layer of the current Python process, so any
library (requests, httpx, urllib, vendor SDKs) that tries to reach a host that
isn't on the allow-list fails fast, before DNS. It guards in-process agents;
for agents in other processes, ``run.isolated()`` (``agentfixture.isolation``) runs them in a container
whose only way out is the run.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
import socket
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable

LOCAL_HOSTS = {"localhost", "localhost.localdomain", "ip6-localhost"}


class EgressBlocked(ConnectionRefusedError):
    """Raised when code inside a run tries to reach a host that isn't allowed."""


class ProductionCredentialsError(RuntimeError):
    """Raised when credentials that look like production keys are present and the policy is "error"."""


def _is_local_ip(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


class EgressGuard:
    _lock = threading.Lock()
    _active: "EgressGuard | None" = None

    def __init__(self, allow: Iterable[str], on_block: Callable[[str, Any], None]):
        self.allow = [a.lower() for a in allow]
        self.on_block = on_block
        self._allowed_ips: set[str] = set()
        self._orig: dict[str, Any] = {}

    def host_allowed(self, host: str | None) -> bool:
        if not host:
            return True
        h = str(host).lower().rstrip(".")
        if h in LOCAL_HOSTS or _is_local_ip(h) or h in self._allowed_ips:
            return True
        return any(fnmatch.fnmatch(h, pat) for pat in self.allow)

    def install(self) -> None:
        with EgressGuard._lock:
            if EgressGuard._active is not None:
                raise RuntimeError("Another run with deny_egress() is already active in this process")
            EgressGuard._active = self
        guard = self
        orig_getaddrinfo = socket.getaddrinfo
        orig_connect = socket.socket.connect
        orig_connect_ex = socket.socket.connect_ex
        self._orig = {"getaddrinfo": orig_getaddrinfo, "connect": orig_connect, "connect_ex": orig_connect_ex}

        def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(host, bytes):
                host = host.decode()
            if not guard.host_allowed(host):
                guard.on_block(str(host), port)
                raise EgressBlocked(f"agentfixture blocked a connection to {host}:{port} (deny_egress is on)")
            result = orig_getaddrinfo(host, port, *args, **kwargs)
            if host and str(host).lower() not in LOCAL_HOSTS:
                for info in result:
                    guard._allowed_ips.add(str(info[4][0]))
            return result

        def _check(sock: socket.socket, address: Any) -> None:
            if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
                host, port = address[0], address[1]
                if not guard.host_allowed(host):
                    guard.on_block(str(host), port)
                    raise EgressBlocked(f"agentfixture blocked a connection to {host}:{port} (deny_egress is on)")

        def connect(sock: socket.socket, address: Any) -> Any:
            _check(sock, address)
            return orig_connect(sock, address)

        def connect_ex(sock: socket.socket, address: Any) -> Any:
            _check(sock, address)
            return orig_connect_ex(sock, address)

        socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
        socket.socket.connect = connect  # type: ignore[method-assign]
        socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]

    def uninstall(self) -> None:
        if not self._orig:
            return
        socket.getaddrinfo = self._orig["getaddrinfo"]  # type: ignore[assignment]
        socket.socket.connect = self._orig["connect"]  # type: ignore[method-assign]
        socket.socket.connect_ex = self._orig["connect_ex"]  # type: ignore[method-assign]
        self._orig = {}
        with EgressGuard._lock:
            EgressGuard._active = None


@dataclass
class CredentialHit:
    variable: str
    kind: str


# Patterns for credentials that should never be present while an agent runs in a virtual world.
CREDENTIAL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Stripe live secret key", re.compile(r"\b(sk|rk)_live_[0-9A-Za-z]{10,}")),
    ("AWS access key id", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abposr]-[0-9A-Za-z-]{10,}")),
    ("GitHub token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{30,}")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[0-9A-Za-z_]{30,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Remote database URL", re.compile(r"\b(postgres(ql)?|mysql|mongodb(\+srv)?)://[^@\s]+@(?!localhost|127\.0\.0\.1|\[::1\])[^\s/]+")),
]


def scan_environment(environ: dict[str, str] | None = None, allow: Iterable[str] = ()) -> list[CredentialHit]:
    """Return environment variables that look like production credentials (names only, never values)."""
    env = os.environ if environ is None else environ
    allowed = set(allow)
    hits = []
    for var, value in env.items():
        if var in allowed or not value:
            continue
        for kind, pattern in CREDENTIAL_PATTERNS:
            if pattern.search(value):
                hits.append(CredentialHit(var, kind))
                break
    return hits
