"""Plumbing shared by the cloud adapters (Google Cloud, Azure): HTTP to emulators, emulator lifecycles,
inventories for checks, and check helpers. Private: the public API lives in ``gcp.py`` and ``azure.py``.
"""

from __future__ import annotations

import copy
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..recorder import HTTPProxy, Recorder, agent_url, summaries
from ..sdk.component import Component, ToolError
from ..sdk.query import Query
from ..spec import ViewSpec
from .runtime import Container, Process, Service, ServiceError, docker_available, free_ports, wait_for_port

# urllib honours HTTP(S)_PROXY; emulators are always local, so never send their traffic through a proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class Response:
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
    wait_until(lambda: http_ready(url), url, timeout, alive)


GRPC_STATUS = {1: "CANCELLED", 2: "UNKNOWN", 3: "INVALID_ARGUMENT", 4: "DEADLINE_EXCEEDED", 5: "NOT_FOUND",
               6: "ALREADY_EXISTS", 7: "PERMISSION_DENIED", 8: "RESOURCE_EXHAUSTED", 9: "FAILED_PRECONDITION",
               10: "ABORTED", 11: "OUT_OF_RANGE", 12: "UNIMPLEMENTED", 13: "INTERNAL", 14: "UNAVAILABLE",
               15: "DATA_LOSS", 16: "UNAUTHENTICATED"}
_STATUS_CODES = {400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
                 409: "already_exists", 412: "precondition_failed"}


def error_detail(body: str) -> str:
    """The human part of an emulator's error body: Google JSON, Azure XML or Azure Table OData JSON."""
    text = body.strip()
    if text.startswith("<"):
        code, msg = re.search(r"<Code>(.*?)</Code>", text, re.S), re.search(r"<Message>(.*?)</Message>", text, re.S)
        if code or msg:
            first = (msg.group(1) if msg else "").strip().splitlines()
            return ": ".join(x for x in (code.group(1).strip() if code else "", first[0] if first else "") if x)
        return text
    try:
        data = json.loads(text)
    except ValueError:
        return text
    err = data.get("error") or data.get("odata.error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        msg = err.get("message", "")
        msg = msg.get("value", "") if isinstance(msg, dict) else str(msg)
        code = err.get("code") if isinstance(err.get("code"), str) else err.get("status", "")
        return ": ".join(x for x in (code, msg.strip().splitlines()[0] if msg.strip() else "") if x) or text
    if err:
        return str(err)
    if isinstance(data, dict) and isinstance(data.get("message"), str):  # grpc-gateway (Spanner), Cosmos DB
        code = data.get("code")
        code = GRPC_STATUS.get(code, str(code)) if isinstance(code, int) else (code or "")
        first = data["message"].strip().splitlines()
        return ": ".join(x for x in (code, first[0] if first else "") if x) or text
    return text


def tool_error(resp: Response, what: str) -> ToolError:
    """Turn an emulator's HTTP error into an error the agent can read."""
    code = _STATUS_CODES.get(resp.status, "emulator_error")
    detail = error_detail(resp.text)
    return ToolError(code, f"{what}: {detail[:300] or f'HTTP {resp.status}'}", status=resp.status)


class SessionProcess(Process):
    """A ``Process`` started in its own session, with its output in a log file.

    Stopping it stops the whole process group: ``gcloud ... emulators start`` runs Java as a child and ``npx``
    runs Node as one, so terminating only the parent would leave the emulator running. Output goes to a file
    rather than a pipe, because a chatty emulator would block once a pipe nobody reads fills up.
    """

    def __init__(self, argv: Sequence[str], ports: Sequence[str] = ("port",), *, log: str | None = None,
                 **kw: Any):
        super().__init__(argv, ports, **kw)
        self.log = log or os.devnull
        self._log_fh: Any = None

    def start(self) -> "SessionProcess":
        if self._proc is not None:
            return self
        self.ports = dict(zip(self.port_names, free_ports(len(self.port_names)), strict=True))
        argv = [a.format(**self.ports) for a in self.argv]
        self._log_fh = open(self.log, "ab")
        try:
            self._proc = subprocess.Popen(argv, env={**os.environ, **self.env}, cwd=self.cwd, start_new_session=True,
                                          stdin=subprocess.DEVNULL, stdout=self._log_fh, stderr=subprocess.STDOUT)
        except OSError as e:
            self._log_fh.close()
            raise ServiceError(f"Couldn't start {argv[0]!r}: {e}") from e
        if self.wait:
            try:
                wait_for_port(self.ports[self.wait], timeout=self.timeout, alive=lambda: self.running)
            except ServiceError as e:
                err = self._stderr()
                self.stop()
                raise ServiceError(f"{e}. {os.path.basename(argv[0])} said: {err}" if err else str(e)) from None
        return self

    def _stderr(self) -> str:
        try:
            with open(self.log, "rb") as f:
                return f.read().decode(errors="replace").strip()[-500:]
        except OSError:
            return ""

    def stop(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if hasattr(os, "killpg"):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
                pass
            try:  # whatever is left of the group (an emulator's child that ignored SIGTERM)
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        super().stop()
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None


class PortContainer(Container):
    """A ``Container`` whose command may use ``{name}`` placeholders for the host ports, like ``Process``.

    fake-gcs-server needs to know the host port it is reached on, to put it in the URLs it hands out.
    """

    def _cli(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        n = len(self.command)
        if args and args[0] == "run" and n:
            args = (*args[:-n], *(a.format(**self.ports) for a in args[-n:]))
        return super()._cli(*args, timeout=timeout)


@dataclass
class Backend:
    """How one cloud service is reached: a started Service, or an endpoint someone else runs."""

    service: str
    url: str = ""  # base URL, e.g. http://127.0.0.1:8085
    proc: Service | None = None
    how: str = "endpoint"  # "endpoint", "local" or "docker"
    ready_path: str = "/"
    url_of: Callable[[Service], str] | None = None  # the base URL once ``proc`` has started (ports are picked then)
    # Where agent code is sent, when that isn't ``url``: the Spanner emulator serves REST (the adapter's tools) on
    # one port and gRPC (the client libraries) on another. Set directly, or by ``agent_of`` once ``proc`` started.
    agent: str = ""
    agent_of: Callable[[Service], str] | None = None
    # Readiness, when answering HTTP on ``url + ready_path`` isn't it (a gRPC-only emulator, a health port).
    ready: Callable[["Backend"], bool] | None = None


def endpoint_url(value: str) -> str:
    """``host:port`` or a URL -> ``http://host:port`` without a trailing slash."""
    v = value.strip().rstrip("/")
    return v if "://" in v else f"http://{v}"


def host_port(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0]


class Inventory:
    """What a cloud adapter holds right now, as tables for checks: ``run["azure"].containers.where(...)``."""

    def __init__(self, component: str, tables: Mapping[str, list[dict[str, Any]]]):
        self._component = component
        self._tables = {k: list(v) for k, v in tables.items()}

    def __getattr__(self, name: str) -> Query:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._tables:
            return Query(self._tables[name])
        raise AttributeError(f"{self._component!r} has no table {name!r} (tables: {', '.join(self._tables) or 'none'})")

    def dump(self) -> dict[str, list[dict[str, Any]]]:
        return copy.deepcopy(self._tables)

    def __dir__(self) -> list[str]:
        return list(self._tables)

    def __repr__(self) -> str:
        counts = ", ".join(f"{k}={len(v)}" for k, v in self._tables.items())
        return f"<Inventory {self._component} {counts}>"


@dataclass
class CheckSet:
    """A small namespace of built-in check helpers, exposed as ``azure.checks`` / ``gcp.checks``."""

    checks: dict[str, Callable[..., Callable[[], bool]]] = field(default_factory=dict)

    def __getattr__(self, name: str) -> Callable[..., Callable[[], bool]]:
        try:
            return self.checks[name]
        except KeyError:
            raise AttributeError(f"No built-in check {name!r}. Checks: {', '.join(self.checks)}") from None

    def __dir__(self) -> list[str]:
        return list(self.checks)


def find_adapter(run: Any, cls: type, name: str | None) -> "CloudComponent":
    if name is not None:
        comp = run.components[name]
        if not isinstance(comp, cls):
            raise TypeError(f"Component {name!r} isn't a {cls.__name__} adapter")
        return comp
    for comp in run.components.values():
        if isinstance(comp, cls):
            return comp
    raise LookupError(f"No {cls.__name__} component in this run")


class CloudComponent(Component):
    """Base for adapters that wrap one emulator per cloud service.

    Subclasses define ``SERVICES``, ``_backend(service)`` (how to start or reach it), ``_inventory()``,
    ``_capture()`` / ``_restore(snapshot)`` and ``_seed_world(seed)``. Tools are named ``<service>_<verb>``
    and only the tools of the services you asked for are exposed.

    With ``record`` on (the default), each service gets a recording proxy and ``agent_url(service)`` (what
    ``environ()`` hands out) points at it; ``_summarizer(service)`` names the requests. The adapter's own calls
    use ``url(service)``, the emulator itself, so they are never logged as the agent's.
    """

    mode = "emulator"
    view_kind = "table"
    SERVICES: tuple[str, ...] = ()
    TOOL_PREFIX: dict[str, str] = {}  # tool-name prefix -> service

    def __init__(self, services: Iterable[str], name: str | None = None, *, seed: Any = None, backend: str = "auto",
                 endpoints: Mapping[str, str] | None = None, startup_timeout: float = 120.0, summary: str | None = None,
                 record: bool = True):
        super().__init__(name, summary=summary)
        self.record = record
        self.services = list(dict.fromkeys(services))
        unknown = [s for s in self.services if s not in self.SERVICES]
        if unknown or not self.services:
            raise ValueError(f"{type(self).__name__} services must be some of {list(self.SERVICES)}; got {self.services}")
        if backend not in ("auto", "local", "docker"):
            raise ValueError("backend must be 'auto', 'local' or 'docker'")
        bad = [s for s in (endpoints or {}) if s not in self.SERVICES]
        if bad:
            raise ValueError(f"endpoints for unknown services: {bad}")
        self.backend = backend
        self.endpoints = {k: endpoint_url(v) for k, v in (endpoints or {}).items()}
        self.startup_timeout = startup_timeout
        self.world_seed = seed
        for tname in list(self._tools):
            svc = self.TOOL_PREFIX.get(tname.split("_", 1)[0])
            if svc is not None and svc not in self.services:
                del self._tools[tname]
        self._reset_runtime()

    def _reset_runtime(self) -> None:
        self._backends: dict[str, Backend] = {}
        self._snaps: dict[str, Any] = {}
        self._final: dict[str, list[dict[str, Any]]] | None = None
        self._tmp: str | None = None
        self._recorder: Recorder | None = None
        self._proxies: dict[str, HTTPProxy] = {}

    def __deepcopy__(self, memo: dict[int, Any]) -> "CloudComponent":
        other = copy.copy(self)
        other._store = None
        other._ctx = None
        other._tools = dict(self._tools)
        other.services = list(self.services)
        other.endpoints = dict(self.endpoints)
        other.world_seed = copy.deepcopy(self.world_seed, memo)
        other._reset_runtime()
        return other

    # -- lifecycle -------------------------------------------------------
    def _backend(self, service: str) -> Backend:  # pragma: no cover - interface
        raise NotImplementedError

    def _summarizer(self, service: str) -> summaries.Summarizer:
        return summaries.generic(service)

    def _proxy_for(self, service: str) -> HTTPProxy | None:
        """The recording proxy agent code reaches ``service`` through (None with ``record`` off). Created on
        first use, so an emulator can be told its public address before it starts."""
        if self._recorder is None:
            return None
        if service not in self._proxies:
            self._proxies[service] = self._recorder.http(None, service, self._summarizer(service))
        return self._proxies[service]

    def provision(self, ctx: Any) -> None:
        super().provision(ctx)
        self._reset_runtime()
        self._tmp = tempfile.mkdtemp(prefix=f"agentfixture-{self.name}-")
        if self.record:
            self._recorder = Recorder(ctx, self.name)
        try:
            for svc in self.services:
                b = self._backend(svc)
                self._backends[svc] = b
                alive = None
                if b.proc is not None:
                    b.proc.start()  # a process shared by several services (Azurite) starts once
                    alive = _alive(b.proc)
                if b.url_of is not None:
                    b.url = b.url_of(b.proc)  # type: ignore[arg-type]
                if b.agent_of is not None:
                    b.agent = b.agent_of(b.proc)  # type: ignore[arg-type]
                if b.ready is not None:
                    wait_until(functools.partial(b.ready, b), f"{svc} at {b.url}", self.startup_timeout, alive)
                else:
                    wait_http(b.url + b.ready_path, self.startup_timeout, alive)
                target = b.agent or b.url
                if target.startswith("http://"):  # an https endpoint someone else runs isn't proxied
                    proxy = self._proxy_for(svc)
                    if proxy is not None:
                        proxy.target = "http://" + host_port(target)
            self._prepare()
            if self.world_seed:
                self._seed_world(self.world_seed)
        except BaseException:
            self.stop()
            raise

    def _prepare(self) -> None:
        """Called once every emulator answers, before seeding (create what the services need to exist)."""

    def stop(self) -> None:
        """Keep a final inventory (so checks still work after the run stops), then stop the emulators."""
        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None
            self._proxies = {}
        if self._backends and self._final is None:
            try:
                self._final = self._inventory()
            except Exception:  # an emulator that already died shouldn't stop the others from stopping
                self._final = None
        for b in self._backends.values():
            if b.proc is not None:
                b.proc.stop()
        self._backends = {}
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    @property
    def running(self) -> bool:
        return bool(self._backends)

    def url(self, service: str) -> str:
        """Base URL of a service's emulator, e.g. ``http://127.0.0.1:54012``."""
        if service not in self._backends:
            raise ToolError("service_not_running", f"{service} isn't running in {self.name!r} (services: {self.services})")
        return self._backends[service].url

    def agent_url(self, service: str) -> str:
        """The URL agent code should use for ``service``: the recording proxy's when ``record`` is on (requests
        through it are logged), else the emulator's."""
        base = self.url(service)
        base = self._backends[service].agent or base
        proxy = self._proxies.get(service)
        return agent_url(base, proxy if proxy is not None and proxy.target else None)

    # -- state -----------------------------------------------------------
    def _inventory(self) -> dict[str, list[dict[str, Any]]]:  # pragma: no cover - interface
        raise NotImplementedError

    def _capture(self) -> Any:  # pragma: no cover - interface
        raise NotImplementedError

    def _restore(self, snap: Any) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def _seed_world(self, seed: Any) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def dump(self) -> dict[str, Any]:
        if self._backends:
            return self._inventory()
        return copy.deepcopy(self._final) if self._final is not None else {}

    def state(self) -> Inventory:  # type: ignore[override]
        return Inventory(self.name, self.dump())

    def snapshot(self) -> str:
        if not self._backends:
            raise RuntimeError(f"{self.name!r} isn't running")
        self._snap_n += 1
        sid = f"{self.name}-s{self._snap_n}"
        self._snaps[sid] = self._capture()
        return sid

    def restore(self, snapshot_id: str) -> None:
        if not self._backends:
            raise RuntimeError(f"{self.name!r} isn't running")
        self._restore(self._snaps[snapshot_id])

    def view(self) -> ViewSpec:
        return ViewSpec("table", {"mode": "emulator", "services": list(self.services)})

    def describe(self) -> list[str]:
        how = ", ".join(f"{s} ({b.how})" for s, b in self._backends.items()) or "stopped"
        return [f"emulators: {how}"] + [f"{t}: {len(rows)}" for t, rows in self.dump().items()]


def _alive(proc: Service) -> Callable[[], bool]:
    return lambda: proc.running


def docker_or_error(what: str) -> None:
    if not docker_available():
        raise ServiceError(f"{what} needs Docker (not running here) or a local install. {LOCAL_HINT}")


LOCAL_HINT = "Pass backend='local' with the emulator installed, or endpoints={...} for one you started yourself."


def which(cmd: str | Sequence[str] | None) -> list[str] | None:
    """Resolve an emulator command: a list is used as is, a string must be on PATH (or be a path)."""
    if cmd is None:
        return None
    if not isinstance(cmd, str):
        return list(cmd)
    found = shutil.which(cmd)
    return [found] if found else None
