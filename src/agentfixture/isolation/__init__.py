"""Container isolation: run the agent's own process in a Docker container whose only way out is the run.

``deny_egress()`` patches sockets in the Python process that runs the world, so an agent in another process can
ignore it. Here the agent runs in a container on an ``--internal`` Docker network, which has no route to the
internet, the host or your LAN::

    with env.run() as run:
        result = run.isolated(["python", "agent.py"], image="python:3.12-slim",
                              volumes=["./agent:/app:ro"], workdir="/app",
                              allow=["api.anthropic.com"], env={"ANTHROPIC_API_KEY": key})
    assert result.returncode == 0 and not run.blocked

Inside the container:

- The run's MCP endpoint (``$AGENTFIXTURE_MCP_URL``) and every emulator address in ``run.environ()`` answer at the
  same ``127.0.0.1`` addresses as on the host, so the agent's configuration doesn't change.
- ``HTTP_PROXY``/``HTTPS_PROXY`` point at an egress proxy that reaches only the hosts in ``allow`` (by default the
  run's ``deny_egress`` allow-list; nothing if there is none). Refused requests become ``egress_blocked``
  findings, like the in-process guard's.
- Every DNS lookup fails, and the names looked up that aren't allowed are reported as findings too, so code that
  ignores the proxy variables fails closed and still shows up in the report.
- The environment is ``run.environ()`` plus ``env``, nothing else from your shell, and it goes through the
  production-credential tripwire first.

How: two small sidecar containers run ``sidecar.py`` from this package. ``local`` owns the network namespace the
agent joins (``--network container:...``) and serves the loopback addresses; it is on the internal network only.
``gateway`` is on the internal network and Docker's default bridge, and forwards a fixed set of ports to relays this
process opens on the bridge's address. Nothing in the agent's namespace can open any other connection. See
docs/ISOLATION.md.

Docker is driven through its CLI, so nothing extra is installed.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Iterable, Mapping, Sequence

from ..guard import ProductionCredentialsError, scan_environment
from .proxy import EgressProxy, Relay

DEFAULT_SIDECAR_IMAGE = "python:3.12-alpine"
GATEWAY_ALIAS = "agentfixture-gateway"
LABEL = "agentfixture=1"
ISOLATION_LABEL = "agentfixture.isolation"  # its value is the sandbox's id; find leftovers with --filter label=...
MCP_URL_VAR = "AGENTFIXTURE_MCP_URL"
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")
NO_PROXY_HOSTS = ("localhost", "127.0.0.1", "::1")
# Passed to the container inline (-e KEY=VALUE) rather than through the docker CLI's own environment, where they
# would change what the CLI does.
_CLIENT_VARS = re.compile(r"^(PATH|HOME|DOCKER_.*|XDG_.*|SSL_CERT_.*|HTTPS?_PROXY|https?_proxy|NO_PROXY|no_proxy)$")
_LOOPBACK_URL = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\]):(\d{1,5})(?!\d)")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


class IsolationError(RuntimeError):
    """Container isolation couldn't start: Docker missing or not running, a sidecar failed, and so on."""


@dataclass
class IsolatedResult:
    """What ``run.isolated()`` returns."""

    returncode: int
    timed_out: bool = False
    stdout: str | None = None  # with capture=True
    stderr: str | None = None
    blocked: list[dict[str, Any]] = field(default_factory=list)  # egress_blocked findings from this container
    egress: list[tuple[str, int]] = field(default_factory=list)  # (host, port) let through the egress proxy
    mcp_url: str | None = None
    hardened: bool = False  # the host's address on the internal network was made unreachable too

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.blocked


def loopback_ports(environ: Mapping[str, str]) -> set[int]:
    """Ports of loopback services named in ``environ``: ``http://127.0.0.1:4566``, ``PUBSUB_EMULATOR_HOST=
    localhost:8085``, ``SMTP_HOST=127.0.0.1`` with ``SMTP_PORT=1025``, ``PGHOST``/``PGPORT``..."""
    ports = {int(m) for v in environ.values() for m in _LOOPBACK_URL.findall(v or "")}
    for key, value in environ.items():
        if key.upper().endswith("PORT") and value.strip().isdigit():
            stem = key[:-4]
            if environ.get(stem + "HOST", "").strip().lower() in _LOOPBACK_HOSTS:
                ports.add(int(value))
    return {p for p in ports if 0 < p < 65536}


def sidecar_source() -> str:
    return importlib.resources.files(__package__).joinpath("sidecar.py").read_text(encoding="utf-8")


class DockerCLI:
    """The few docker commands isolation needs. Tests swap in a fake."""

    def __init__(self, docker: str = "docker"):
        self.docker = docker

    def path(self) -> str:
        exe = shutil.which(self.docker)
        if exe is None:
            raise IsolationError(f"Container isolation needs Docker, and there's no {self.docker!r} on PATH. "
                                 "Install Docker (or Docker Desktop), or run the agent in-process with deny_egress().")
        return exe

    def __call__(self, *args: str, timeout: float = 120, env: Mapping[str, str] | None = None,
                 capture: bool = True, check: bool = True) -> subprocess.CompletedProcess[str]:
        try:
            r = subprocess.run([self.path(), *args], capture_output=capture, text=True, timeout=timeout,
                               env=dict(env) if env is not None else None)
        except subprocess.TimeoutExpired:
            raise IsolationError(f"docker {args[0]} timed out after {timeout:.0f}s") from None
        except OSError as e:
            raise IsolationError(f"Couldn't run docker: {e}") from None
        if check and r.returncode != 0:
            raise IsolationError(f"docker {' '.join(args[:2])} failed: {(r.stderr or '').strip()[-800:]}")
        return r

    def foreground(self, args: Sequence[str], *, env: Mapping[str, str], capture: bool,
                   timeout: float | None) -> subprocess.CompletedProcess[str]:
        """Run ``docker ARGS`` and wait, with its output going to ours unless ``capture``. Raises
        ``subprocess.TimeoutExpired`` on timeout."""
        return subprocess.run([self.path(), *args], env=dict(env), text=True, capture_output=capture, timeout=timeout)

    def follow(self, name: str) -> "subprocess.Popen[str]":
        """``docker logs -f NAME``: the container's output from the start, until it exits."""
        return subprocess.Popen([self.path(), "logs", "-f", name], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)


class _Sidecar:
    """A running sidecar container and a thread reading its JSON events."""

    def __init__(self, name: str, proc: Any, on_event: Any):
        self.name = name
        self.ready = threading.Event()
        self.ready_info: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.output: list[str] = []
        self._proc = proc
        self._on_event = on_event
        self._thread = threading.Thread(target=self._read, args=(proc.stdout,), name=f"agentfixture-{name}",
                                        daemon=True)
        self._thread.start()

    def _read(self, stream: IO[str]) -> None:
        for line in stream:
            line = line.strip()
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if not isinstance(ev, dict) or "event" not in ev:
                self.output.append(line)
                continue
            self.events.append(ev)
            if ev["event"] == "ready":
                self.ready_info = ev
                self.ready.set()
            try:
                self._on_event(ev)
            except Exception:
                pass
        self.ready.set()  # the container ended: stop waiting either way

    def wait_ready(self, timeout: float) -> dict[str, Any]:
        self.ready.wait(timeout)
        if not self.ready_info:
            said = "; ".join([*self.output[-5:], *(e.get("message", "") for e in self.events if e["event"] == "error")])
            raise IsolationError(f"The {self.name} sidecar didn't start within {timeout:.0f}s"
                                 + (f": {said}" if said else ""))
        return self.ready_info

    def join(self, timeout: float = 5.0) -> None:
        self._thread.join(timeout)
        if self._thread.is_alive():  # pragma: no cover - only if docker logs hangs
            self._proc.kill()


class Isolation:
    """One isolated sandbox for a run: an internal network, two sidecars and the host-side relays.

    ``start()`` sets it up; ``run_command(cmd)`` runs the agent in a new container (as many times as you like);
    ``stop()`` removes everything. ``run.isolated(cmd, ...)`` does all three. Options:

    - ``image``: the agent's image. Your code goes in through ``volumes`` (``"./agent:/app:ro"``) and ``workdir``.
    - ``allow``: hosts the agent may reach through the egress proxy (glob patterns). Default: the run's
      ``deny_egress`` allow-list, or nothing.
    - ``env``: extra environment variables (your model key, say). ``run.environ()`` is always included.
    - ``mcp``: serve the run's tools over MCP and set ``$AGENTFIXTURE_MCP_URL`` (default: if ``mcp`` is installed).
    - ``expose``: more host loopback ports to make reachable, beyond the ones ``run.environ()`` names.
    - ``docker_args``: more ``docker run`` options for the agent's container (``--user``, ``--memory``...).
    - ``dns``: report DNS lookups (default on). ``sidecar_image``: any image with ``python3`` (default
      ``python:3.12-alpine``).
    """

    def __init__(self, run: Any, image: str, *, allow: Iterable[str] | None = None,
                 env: Mapping[str, str] | None = None, mcp: bool | None = None, expose: Iterable[int] = (),
                 volumes: Iterable[str] = (), workdir: str | None = None, docker_args: Sequence[str] = (),
                 dns: bool = True, sidecar_image: str = DEFAULT_SIDECAR_IMAGE, startup_timeout: float = 60.0,
                 docker: str | DockerCLI = "docker"):
        self.run = run
        self.image = image
        egress = getattr(run.env, "egress_allow", None)
        self.allow = list(allow) if allow is not None else list(egress or [])
        self.env = dict(env or {})
        self.mcp = mcp
        self.expose = {int(p) for p in expose}
        self.volumes = list(volumes)
        self.workdir = workdir
        self.docker_args = list(docker_args)
        self.dns = dns
        self.sidecar_image = sidecar_image
        self.startup_timeout = startup_timeout
        self.docker = DockerCLI(docker) if isinstance(docker, str) else docker
        self.id = uuid.uuid4().hex[:10]
        self.network = f"agentfixture-{self.id}"
        self.gateway_name = f"agentfixture-{self.id}-gateway"
        self.local_name = f"agentfixture-{self.id}-local"
        self.mcp_url: str | None = None
        self.hardened = False
        self.container_env: dict[str, str] = {}
        self.blocked: list[dict[str, Any]] = []
        self._dns_seen: set[str] = set()
        self._servers: list[Any] = []
        self._proxy: EgressProxy | None = None
        self._sidecars: list[_Sidecar] = []
        self._containers: list[str] = []
        self._network_created = False
        self._tmp: str | None = None
        self._started = False
        self._lock = threading.Lock()

    # -- findings -------------------------------------------------------------------------------------------------
    def _blocked(self, host: str, port: int | None, via: str) -> None:
        from ..integrations._common import run_lock

        with run_lock(self.run):
            before = len(self.run.findings)
            self.run._on_blocked(host, port, via=via)
            self.blocked.extend(self.run.findings[before:])

    def _on_local_event(self, ev: dict[str, Any]) -> None:
        if ev["event"] == "locked":
            self.hardened = bool(ev.get("ok"))
        elif ev["event"] == "ipv6" and not ev.get("ok"):
            warnings.warn(f"Couldn't remove IPv6 addresses in the isolated sandbox: {ev.get('error')}", stacklevel=2)
        elif ev["event"] == "dns":
            name = str(ev.get("name") or "").lower().rstrip(".")
            if not name or name in ("localhost", GATEWAY_ALIAS) or (self._proxy and self._proxy.host_allowed(name)):
                return
            with self._lock:
                if name in self._dns_seen:
                    return
                self._dns_seen.add(name)
            self._blocked(name, None, "dns")

    # -- set-up ---------------------------------------------------------------------------------------------------
    def _check_credentials(self, env: Mapping[str, str]) -> None:
        mode = getattr(self.run.env, "credentials", "warn")
        if mode == "off":
            return
        hits = scan_environment(dict(env), allow=getattr(self.run.env, "allow_env", ()))
        if not hits:
            return
        for hit in hits:
            self.run.findings.append({"kind": "production_credentials", "variable": hit.variable,
                                      "looks_like": hit.kind, "t": self.run.now, "where": "isolated container"})
        names = ", ".join(f"{h.variable} ({h.kind})" for h in hits)
        msg = (f"The isolated container's environment has variables that look like production credentials: {names}. "
               "Leave them out, or allow them with Env.builder(...).credentials(allow=[...]).")
        if mode == "error":
            raise ProductionCredentialsError(msg)
        warnings.warn(msg, stacklevel=4)

    def _host_address(self) -> tuple[str, str]:
        """``(bind, target)``: where the host relays listen, and how the gateway container reaches them."""
        r = self.docker("network", "inspect", "bridge", "--format", "{{range .IPAM.Config}}{{.Gateway}} {{end}}",
                        check=False)
        for candidate in (r.stdout or "").split():
            if ":" in candidate:
                continue
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.bind((candidate, 0))
            except OSError:
                continue  # Docker Desktop: the bridge lives in a VM, not on this machine
            finally:
                probe.close()
            return candidate, candidate
        return "127.0.0.1", "host.docker.internal"

    def _labels(self) -> list[str]:
        return ["--label", LABEL, "--label", f"{ISOLATION_LABEL}={self.id}"]

    def _start_sidecar(self, name: str, args: list[str], script_args: list[str], on_event: Any) -> _Sidecar:
        # No --rm: if it fails to start, its output is still there to read. stop() removes it, even if docker run
        # failed halfway.
        self._containers.append(name)
        self.docker("run", "-d", "--name", name, *self._labels(), *args, self.sidecar_image,
                    "python3", "-c", sidecar_source(), *script_args, timeout=600)
        car = _Sidecar(name, self.docker.follow(name), on_event)
        self._sidecars.append(car)
        return car

    def start(self) -> "Isolation":
        if self._started:
            return self
        self._started = True
        try:
            self._start()
        except BaseException:
            self.stop()
            raise
        return self

    def _start(self) -> None:
        run = self.run
        self.docker("version", "--format", "{{.Server.Version}}", timeout=30)  # a clear error if no daemon
        run.start()
        if self.mcp is not False:
            try:
                self.mcp_url = run.serve_mcp()
            except ImportError:
                if self.mcp:
                    raise
        env = {**run.environ(), **self.env}
        if self.mcp_url:
            env[MCP_URL_VAR] = self.mcp_url
        self._check_credentials(env)

        ports = sorted(loopback_ports(env) | self.expose)
        bind, target = self._host_address()
        relays = {p: Relay(("127.0.0.1", p), host=bind).start() for p in ports}
        self._servers.extend(relays.values())
        self._proxy = EgressProxy(self.allow, lambda h, p: self._blocked(h, p, "proxy"), host=bind).start()
        self._servers.append(self._proxy)
        proxy_port = 3128
        while proxy_port in relays:
            proxy_port += 1

        inner = {**{p: relay.port for p, relay in relays.items()}, proxy_port: self._proxy.port}
        self.docker("network", "create", "--internal", *self._labels(), self.network)
        self._network_created = True
        subnet_gw = self.docker("network", "inspect", self.network, "--format",
                                "{{range .IPAM.Config}}{{.Gateway}} {{end}}", check=False).stdout.split()

        gateway = self._start_sidecar(
            self.gateway_name,
            ["--network", self.network, "--network-alias", GATEWAY_ALIAS, "--cap-drop", "ALL",
             "--cap-add", "NET_BIND_SERVICE", "--add-host", "host.docker.internal:host-gateway"],
            ["gateway", *[a for p, q in inner.items() for a in ("--map", f"{p}={target}:{q}")]],
            lambda ev: None)
        gateway.wait_ready(self.startup_timeout)
        # Only now does the gateway get a route out, after it has bound to its internal address.
        self.docker("network", "connect", "bridge", self.gateway_name)
        if target != "host.docker.internal":  # on a real bridge: only the gateway may connect
            peer = self.docker("inspect", "--format", "{{(index .NetworkSettings.Networks \"bridge\").IPAddress}}",
                               self.gateway_name).stdout.strip()
            if peer:
                for server in self._servers:
                    server.allowed_peers = {peer}

        local_args = ["local", *[a for p in inner for a in ("--map", f"{p}={GATEWAY_ALIAS}:{p}")]]
        local_args += [a for ip in subnet_gw if ":" not in ip for a in ("--block-ip", ip)] + ["--no-ipv6"]
        if self.dns:
            local_args.append("--dns")
        local = self._start_sidecar(
            self.local_name,
            ["--network", self.network, "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
             "--cap-add", "NET_BIND_SERVICE"],
            local_args, self._on_local_event)
        local.wait_ready(self.startup_timeout)

        proxy_url = f"http://127.0.0.1:{proxy_port}"
        no_proxy = [h for h in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",") if h.strip()]
        no_proxy += [h for h in NO_PROXY_HOSTS if h not in no_proxy]
        env.update({k: proxy_url for k in PROXY_VARS})
        env["NO_PROXY"] = env["no_proxy"] = ",".join(no_proxy)
        self.container_env = env
        if self.dns:
            self._tmp = tempfile.mkdtemp(prefix="agentfixture-isolation-")
            Path(self._tmp, "resolv.conf").write_text("nameserver 127.0.0.1\noptions attempts:1 timeout:1\n")
        run._isolations.append(self)

    # -- running the agent ----------------------------------------------------------------------------------------
    def command_args(self, cmd: Sequence[str], name: str) -> tuple[list[str], dict[str, str]]:
        """The ``docker run`` arguments for the agent, and the docker CLI's environment (which carries the values
        of ``-e KEY`` options, so secrets never appear in a process list)."""
        args = ["run", "--rm", "--name", name, *self._labels(), "--network", f"container:{self.local_name}",
                "--cap-drop", "NET_ADMIN", "--cap-drop", "NET_RAW", "--security-opt", "no-new-privileges"]
        if self._tmp:
            args += ["-v", f"{Path(self._tmp, 'resolv.conf')}:/etc/resolv.conf:ro"]
        cli_env = dict(os.environ)  # the docker CLI's own settings; only the -e names reach the container
        for key, value in self.container_env.items():
            if _CLIENT_VARS.match(key):
                args += ["-e", f"{key}={value}"]
            else:
                args += ["-e", key]
                cli_env[key] = value
        for vol in self.volumes:
            src, sep, rest = vol.partition(":")
            if sep and (src.startswith(".") or src.startswith("~")):
                vol = f"{Path(src).expanduser().resolve()}:{rest}"
            args += ["-v", vol]
        if self.workdir:
            args += ["-w", self.workdir]
        args += [*self.docker_args, self.image, *cmd]
        return args, cli_env

    def run_command(self, cmd: Sequence[str] | str, *, timeout: float | None = None,
                    capture: bool = False) -> IsolatedResult:
        """Run ``cmd`` in a new container of ``image`` in the sandbox and wait for it. Output goes to this
        process's stdout and stderr unless ``capture``. A timeout kills the container (returncode 124)."""
        if not self._started:
            self.start()
        argv = [cmd] if isinstance(cmd, str) else list(cmd)
        name = f"agentfixture-{self.id}-agent-{uuid.uuid4().hex[:6]}"
        args, cli_env = self.command_args(argv, name)
        before = len(self.blocked)
        egress_before = len(self._proxy.connections) if self._proxy else 0
        try:
            r = self.docker.foreground(args, env=cli_env, capture=capture, timeout=timeout)
            result = IsolatedResult(r.returncode, stdout=r.stdout, stderr=r.stderr)
        except subprocess.TimeoutExpired as e:
            self.docker("rm", "-f", name, check=False, timeout=60)
            out, err = e.stdout, e.stderr
            result = IsolatedResult(124, timed_out=True,
                                    stdout=out.decode(errors="replace") if isinstance(out, bytes) else out,
                                    stderr=err.decode(errors="replace") if isinstance(err, bytes) else err)
        self._sync_local()
        result.blocked = self.blocked[before:]
        result.egress = list(self._proxy.connections[egress_before:]) if self._proxy else []
        result.mcp_url = self.mcp_url
        result.hardened = self.hardened
        return result

    def _sync_local(self) -> None:
        """Read the local sidecar's output once more, so DNS lookups the agent made just before it exited are in
        the findings when ``run_command`` returns (the follower thread may not have reached them yet)."""
        r = self.docker("logs", self.local_name, check=False, timeout=60)
        for line in (r.stdout or "").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("event") == "dns":
                self._on_local_event(ev)

    # -- tear-down ------------------------------------------------------------------------------------------------
    def stop(self) -> None:
        sidecars, self._sidecars = self._sidecars, []
        containers, self._containers = self._containers, []
        for name in containers:
            self.docker("rm", "-f", name, check=False, timeout=60)
        for car in sidecars:  # the DNS events still in the pipe land before we return
            car.join()
        if self._network_created:
            self.docker("network", "rm", self.network, check=False, timeout=60)
            self._network_created = False
        servers, self._servers = self._servers, []
        for s in servers:
            s.stop()
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None
        isolations = getattr(self.run, "_isolations", [])
        if self in isolations:
            isolations.remove(self)
        self._started = False

    def __enter__(self) -> "Isolation":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def isolation_available(docker: str = "docker") -> bool:
    """True if Docker is installed and its daemon answers, so ``run.isolated()`` can work."""
    from ..adapters.runtime import docker_available

    return shutil.which(docker) is not None and docker_available()


__all__ = ["DEFAULT_SIDECAR_IMAGE", "DockerCLI", "IsolatedResult", "Isolation", "IsolationError", "loopback_ports",
           "isolation_available"]
