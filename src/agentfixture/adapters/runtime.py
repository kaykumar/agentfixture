"""Start and stop the emulators that adapters wrap (Docker containers or local processes), wait until they are
ready, and send them HTTP requests. Adapter authors import these names from ``agentfixture.adapters.sdk``.

Kept dependency-free on purpose: Docker is driven through its CLI, so adapters work wherever
``docker`` is on the PATH and the daemon is running, and nothing extra is installed.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence


class ServiceError(RuntimeError):
    """An emulator could not be started (Docker missing, image failed, port never opened...)."""


def free_port() -> int:
    """A TCP port on 127.0.0.1 that is free right now."""
    return free_ports(1)[0]


def free_ports(n: int) -> list[int]:
    """``n`` different TCP ports on 127.0.0.1 that are free right now.

    All the sockets stay open until every port is chosen, so the OS can't hand out the same port twice
    (calling ``free_port()`` n times can).
    """
    socks = []
    try:
        for _ in range(n):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            socks.append(s)
            s.bind(("127.0.0.1", 0))
        return [int(s.getsockname()[1]) for s in socks]
    finally:
        for s in socks:
            s.close()


def wait_for_port(port: int, host: str = "127.0.0.1", timeout: float = 30.0,
                  alive: Callable[[], bool] | None = None) -> None:
    """Block until something accepts connections on ``host:port``. ``alive`` lets callers stop early if the
    process died."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if alive is not None and not alive():
            raise ServiceError(f"The emulator exited before port {port} opened")
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise ServiceError(f"Nothing listened on {host}:{port} within {timeout:.0f}s")


# urllib honours HTTP(S)_PROXY; emulators are always local, so never send their traffic through a proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class Response:
    """An emulator's answer to ``http()``: status, lower-cased headers and the raw body."""

    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        return json.loads(self.body or b"{}")

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def http(method: str, url: str, body: bytes | None = None, headers: Mapping[str, str] | None = None,
         timeout: float = 15.0) -> Response:
    """One HTTP request to an emulator. HTTP errors come back as a Response; a dead emulator raises ServiceError."""
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
    except urllib.error.HTTPError as e:
        return Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ServiceError(f"The emulator at {url.split('?')[0]} didn't answer: {reason}") from None


def http_ready(url: str) -> bool:
    """True once something at ``url`` answers HTTP at all (any status). Docker accepts connections on a
    published port before the app inside listens, so an open port alone doesn't mean ready."""
    try:
        http("GET", url, timeout=2)
        return True
    except ServiceError:
        return False


def wait_until(ready: Callable[[], bool], what: str, timeout: float, alive: Callable[[], bool] | None = None) -> None:
    """Poll ``ready()`` until it is true; ``alive()`` false (the emulator exited) or the timeout raise."""
    deadline = time.monotonic() + timeout
    while not ready():
        if alive is not None and not alive():
            raise ServiceError(f"The emulator exited before {what} answered")
        if time.monotonic() > deadline:
            raise ServiceError(f"{what} didn't answer within {timeout:.0f}s")
        time.sleep(0.2)


def wait_http(url: str, timeout: float, alive: Callable[[], bool] | None = None) -> None:
    """Block until something at ``url`` answers HTTP (any status); see ``http_ready``."""
    wait_until(lambda: http_ready(url), url, timeout, alive)


def docker_available() -> bool:
    """True if the docker CLI is installed and its daemon answers."""
    if shutil.which("docker") is None:
        return False
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


class Service:
    """Something an adapter starts and stops. ``ports`` maps names to host ports once started."""

    ports: dict[str, int]

    def start(self) -> "Service":  # pragma: no cover - interface
        raise NotImplementedError

    def stop(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    @property
    def running(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def __enter__(self) -> "Service":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


class Process(Service):
    """A local emulator process, e.g. ``moto_server`` or ``azurite``.

    ``argv`` may contain ``{port}`` / ``{<name>}`` placeholders, filled with free ports picked for ``ports``.
    """

    def __init__(self, argv: Sequence[str], ports: Sequence[str] = ("port",), *, env: Mapping[str, str] | None = None,
                 wait: str | None = "port", timeout: float = 30.0, cwd: str | None = None):
        self.argv = list(argv)
        self.port_names = list(ports)
        self.env = dict(env or {})
        self.wait = wait
        self.timeout = timeout
        self.cwd = cwd
        self.ports: dict[str, int] = {}
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: "tempfile._TemporaryFileWrapper[bytes] | None" = None

    def start(self) -> "Process":
        if self._proc is not None:
            return self
        self.ports = dict(zip(self.port_names, free_ports(len(self.port_names)), strict=True))
        argv = [a.format(**self.ports) for a in self.argv]
        # stderr goes to a temporary file, not a pipe: a chatty emulator would block once a pipe's buffer filled
        self._log = tempfile.TemporaryFile()
        try:
            self._proc = subprocess.Popen(argv, env={**os.environ, **self.env}, cwd=self.cwd,
                                          stdout=subprocess.DEVNULL, stderr=self._log)
        except OSError as e:
            self._log.close()
            self._log = None
            raise ServiceError(f"Couldn't start {argv[0]!r}: {e}") from e
        if self.wait:
            try:
                wait_for_port(self.ports[self.wait], timeout=self.timeout, alive=lambda: self.running)
            except ServiceError as e:
                err = self._stderr()
                self.stop()
                raise ServiceError(f"{e}. {argv[0]} said: {err}" if err else str(e)) from None
        return self

    def _stderr(self) -> str:
        """The last part of what the process wrote to stderr."""
        if self._log is None:
            return ""
        self._log.seek(0)
        return self._log.read().decode(errors="replace").strip()[-500:]

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        self._proc = None
        if self._log is not None:
            self._log.close()
            self._log = None


class Container(Service):
    """A Docker container, removed when stopped. Ports are published on 127.0.0.1 only.

    ``ports`` maps names to container ports: ``{"pg": 5432}``. Host ports are picked at start, except those
    given in ``host_ports`` (for emulators that must be reached on the port they listen on).
    """

    def __init__(self, image: str, ports: Mapping[str, int], *, env: Mapping[str, str] | None = None,
                 command: Sequence[str] = (), wait: str | None = None, timeout: float = 60.0,
                 ready: Callable[["Container"], bool] | None = None, docker: str = "docker",
                 host_ports: Mapping[str, int] | None = None):
        self.image = image
        self.container_ports = dict(ports)
        self.host_ports = dict(host_ports or {})
        self.env = dict(env or {})
        self.command = list(command)
        self.wait = wait if wait is not None else next(iter(self.container_ports), None)
        self.timeout = timeout
        self.ready = ready
        self.docker = docker
        self.name = f"agentfixture-{uuid.uuid4().hex[:10]}"
        self.ports: dict[str, int] = {}
        self._id: str | None = None

    def _cli(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run([self.docker, *args], capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise ServiceError("Docker isn't installed (no 'docker' on PATH). Install Docker or use the sim component.") from None
        except subprocess.TimeoutExpired:
            raise ServiceError(f"docker {args[0]} timed out") from None

    def start(self) -> "Container":
        if self._id is not None:
            return self
        picked = [n for n in self.container_ports if n not in self.host_ports]
        self.ports = {**dict(zip(picked, free_ports(len(picked)), strict=True)), **self.host_ports}
        args = ["run", "-d", "--rm", "--name", self.name, "--label", "agentfixture=1"]
        for n, cp in self.container_ports.items():
            args += ["-p", f"127.0.0.1:{self.ports[n]}:{cp}"]
        for k, v in self.env.items():
            args += ["-e", f"{k}={v}"]
        r = self._cli(*args, self.image, *self.command, timeout=600)
        if r.returncode != 0:
            raise ServiceError(f"docker run {self.image} failed: {r.stderr.strip()[-500:]}")
        self._id = r.stdout.strip()
        try:
            if self.wait:
                wait_for_port(self.ports[self.wait], timeout=self.timeout)
            if self.ready is not None:
                deadline = time.monotonic() + self.timeout
                while not self.ready(self):
                    if time.monotonic() > deadline:
                        raise ServiceError(f"{self.image} didn't become ready within {self.timeout:.0f}s")
                    time.sleep(0.25)
        except BaseException:
            self.stop()
            raise
        return self

    def exec(self, *cmd: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        """Run a command inside the container."""
        if self._id is None:
            raise ServiceError("The container isn't running")
        return self._cli("exec", self.name, *cmd, timeout=timeout)

    @property
    def running(self) -> bool:
        return self._id is not None

    def stop(self) -> None:
        if self._id is None:
            return
        self._cli("rm", "-f", self.name, timeout=60)
        self._id = None
