"""The adapter SDK: what you import to wrap an existing emulator as an agentfixture component.

An adapter starts its own copy of an emulator for each run (a Docker container or a local process), points agent
code at it through ``run.environ()``, offers tools that are logged in the action log, supports snapshots, keeps its
final state readable for checks and puts a recording proxy in front of the emulator, so requests agent code sends
straight to it are logged too. ``Adapter`` does the lifecycle; you describe the emulator and write the tools::

    from agentfixture.adapters.sdk import Adapter
    from agentfixture.sdk import State, tool

    class WireMock(Adapter):
        \"\"\"HTTP stubs served by WireMock.\"\"\"

        name = "wiremock"
        image = "wiremock/wiremock:3.9.1"
        container_ports = {"port": 8080}          # name -> port inside the container
        binary_args = ["--port", "{port}"]        # binary="wiremock" runs a local process instead
        ready_path = "/__admin/health"            # polled until it answers 2xx
        examples = [("add_stub", {"url": "/hello", "body": "hi"}), ("list_stubs", {})]

        def environ(self) -> dict[str, str]:
            return {"WIREMOCK_URL": self.agent_url()} if self.running else {}

        def read_state(self) -> dict:
            return {"stubs": self.request("GET", "/__admin/mappings").json()["mappings"]}

        @tool
        def list_stubs(self, s: State) -> list:
            \"\"\"List the stubbed URLs.\"\"\"
            return self.read_state()["stubs"]

**What is stable.** The names in ``__all__`` below, with the hooks and helpers documented on ``Adapter``, follow the
project's compatibility promise: they change only with a deprecation period. Everything else under
``agentfixture.adapters`` (modules starting with ``_``, the built-in adapters' private methods, ``runtime``'s
names that aren't re-exported here) is internal and may change in any release.
"""

from __future__ import annotations

import copy
import json as _json
import time
import warnings
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..recorder import HTTPProxy, PostgresProxy, Recorder, SMTPProxy, summaries
from ..recorder.summaries import Summarizer
from ..sdk.component import Component, State
from ..sdk.query import Query
from ..spec import ViewSpec
from ._cloud import SessionProcess, tool_error
from .runtime import (
    Container,
    Process,
    Response,
    Service,
    ServiceError,
    docker_available,
    free_port,
    free_ports,
    http,
    http_ready,
    wait_for_port,
    wait_http,
    wait_until,
)

__all__ = [
    "Adapter",
    "Container",
    "EmulatorState",
    "Process",
    "Response",
    "Service",
    "ServiceError",
    "SessionProcess",
    "Summarizer",
    "docker_available",
    "free_port",
    "free_ports",
    "http",
    "http_ready",
    "summaries",
    "tool_error",
    "wait_for_port",
    "wait_http",
    "wait_until",
]

_RUNTIME = ("_service", "_recorder", "_proxies", "_snaps", "_writes", "_final")


@dataclass
class _Replay:
    """The default snapshot: how many tool writes had been made, and what ``read_state()`` showed then."""

    writes: int
    state: Any


class EmulatorState:
    """An adapter's state for checks: ``run["wiremock"].stubs.where(method="GET")``.

    Each key of ``read_state()`` is an attribute; lists come back as a ``Query``, other values as they are.
    It works during the run and after it stops (from the final state the adapter kept).
    """

    def __init__(self, component: str, data: Mapping[str, Any]):
        self._component = component
        self._data = dict(data)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._data:
            value = self._data[name]
            return Query(value) if isinstance(value, list) else value
        raise AttributeError(f"{self._component!r} has no {name!r} in its state (has: {', '.join(self._data) or 'nothing'})")

    def dump(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def __dir__(self) -> list[str]:
        return list(self._data)

    def __repr__(self) -> str:
        return f"<EmulatorState {self._component} {', '.join(self._data)}>"


class Adapter(Component):
    """Base class for adapters: components that wrap an emulator which already exists.

    **Describe the emulator** with class attributes (or override ``make_service()``):

    * ``image``: the Docker image, pinned to a version. ``Adapter(image=...)`` overrides it.
    * ``container_ports``: port name -> port inside the container, e.g. ``{"port": 8080}``. Each is published on
      ``127.0.0.1`` at a free host port; ``port(name)`` gives it once the run started.
    * ``container_env``, ``container_command``: the container's environment and command (after the image).
    * ``binary_args``, ``binary_env``: with ``Adapter(binary="cmd")`` the emulator runs as a local process,
      ``[cmd, *binary_args]``, where ``{port}`` (or ``{<name>}``) is replaced by a free port.
    * ``http_ports``: the ports that speak HTTP. Each gets a recording proxy (with ``record`` on) and ``environ()``'s
      default points agent code at the first one.
    * ``ready_path``: polled on the first HTTP port after the port opens, until it answers (any status) - the port
      of a container opens before the program inside listens. ``None`` to only wait for the port.

    **Hooks** you may override, all optional:

    * ``prepare()``: after the emulator answers, before the agent starts: create what must exist, load seed data.
    * ``read_state()``: the emulator's current state as a dict, for checks, reports and ``dump()``. Leave out ids
      and times that differ between runs, so two runs with the same seed compare equal (conformance checks it).
    * ``environ()``: the environment variables agent code should use (through ``agent_url()``).
    * ``capture()`` / ``restore_state(snap)``: snapshots, if the emulator can take them itself. The default replays:
      ``restore`` calls ``reset_emulator()`` and then makes again the mutating tool calls made before the snapshot.
    * ``reset_emulator()``: back to the state right after ``prepare()``. The default restarts the emulator, which
      works for any emulator but takes as long as a start; call the emulator's reset endpoint here if it has one.
    * ``start_recording(recorder)``: which proxies to start. The default puts an HTTP proxy in front of each of
      ``http_ports``; use ``record_smtp()`` / ``record_postgres()`` for other protocols.
    * ``is_ready()``: when the default readiness check (``ready_path``) isn't right.

    **Helpers**: ``running``, ``port(name)``, ``url(name)`` (the emulator itself, for the adapter's own requests),
    ``agent_url(name, path)`` (the proxy when recording, for agent code), ``request(method, path, ...)`` (an HTTP
    request to the emulator that isn't logged as the agent's) and ``tool_error(response, what)``.

    Tools are ``@tool`` methods, as in any component (``agentfixture.sdk``). Mark the ones that change the
    emulator ``mutating=True``: the default snapshot replays them.
    """

    mode = "emulator"
    view_kind = "table"
    resources = []

    image: str | None = None
    container_ports: Mapping[str, int] = {}
    container_env: Mapping[str, str] = {}
    container_command: Sequence[str] = ()
    binary_args: Sequence[str] = ()
    binary_env: Mapping[str, str] = {}
    http_ports: Sequence[str] = ("port",)
    ready_path: str | None = "/"

    def __init__(self, name: str | None = None, *, image: str | None = None, binary: str | Sequence[str] | None = None,
                 docker: str = "docker", timeout: float = 60.0, record: bool = True, **kw: Any):
        super().__init__(name, **kw)
        self.image = image or type(self).image
        self.binary = [binary] if isinstance(binary, str) else (list(binary) if binary else None)
        self.docker = docker
        self.timeout = timeout
        self.record = record  # put recording proxies in front of the emulator (see agentfixture.recorder)
        self._reset_runtime()
        self._final: dict[str, Any] | None = None

    def _reset_runtime(self) -> None:
        self._service: Service | None = None
        self._recorder: Recorder | None = None
        self._proxies: dict[str, Any] = {}
        self._snaps: dict[str, Any] = {}
        self._writes: list[tuple[str, dict[str, Any], str]] = []

    def __deepcopy__(self, memo: dict[int, Any]) -> "Adapter":
        # Each run gets a deep copy of the component: configuration is copied, per-run handles start empty.
        cls = type(self)
        other = cls.__new__(cls)
        memo[id(self)] = other
        for k, v in self.__dict__.items():
            if k in _RUNTIME:
                continue
            if k in ("_store", "_ctx"):
                other.__dict__[k] = None
            elif k == "_tools":
                other.__dict__[k] = dict(v)
            else:
                other.__dict__[k] = copy.deepcopy(v, memo)
        other._reset_runtime()
        other._final = None
        return other

    # -- describing the emulator (hooks) --------------------------------------------------------------------------
    def make_service(self) -> Service:
        """The emulator for one run, not started yet: a ``Process`` with ``binary``, else a ``Container``."""
        ports = list(self.container_ports)
        if self.binary:
            return Process([*self.binary, *self.binary_args], ports=ports or ("port",), env=self.binary_env,
                           wait=ports[0] if ports else None, timeout=self.timeout)
        if not self.image:
            raise ServiceError(f"{type(self).__name__} has no image to run. Pass image=..., or binary=... to run a "
                               "local emulator instead.")
        return Container(self.image, self.container_ports, env=self.container_env, command=self.container_command,
                         timeout=self.timeout, docker=self.docker)

    def is_ready(self) -> bool:
        """True once the emulator can take requests. The default asks ``ready_path`` on the first HTTP port."""
        if self.ready_path is None or not self.http_ports:
            return True
        return http_ready(self.url(self.http_ports[0]) + self.ready_path)

    def prepare(self) -> None:
        """Called once the emulator is ready (and again after ``reset_emulator()``): create what must exist."""

    def read_state(self) -> dict[str, Any]:
        """The emulator's state for checks, reports and ``dump()``. Override it; the default is empty."""
        return {}

    def start_recording(self, recorder: Recorder) -> None:
        """Start the recording proxies. The default proxies each of ``http_ports`` as HTTP."""
        for port in self.http_ports:
            self.record_http(port)

    def summarizer(self, port: str) -> Summarizer:
        """How the proxy on ``port`` names requests in the action log. Default: ``<service>.<METHOD> <path>``,
        anything but GET, HEAD and OPTIONS counted as a change (``summaries.generic``)."""
        return summaries.generic(self.name if port == "port" else port)

    # -- lifecycle ------------------------------------------------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        super().provision(ctx)
        self._reset_runtime()
        self._final = None
        try:
            self._service = self.make_service()
            self._start()
            self.prepare()
            if self.record:
                self._recorder = Recorder(ctx, self.name)
                self.start_recording(self._recorder)
        except BaseException:
            self.stop()
            self._final = None
            raise

    def _start(self) -> None:
        svc = self._service
        assert svc is not None
        svc.start()
        label = f"{type(self).__name__} {self.name!r}"
        deadline = time.monotonic() + self.timeout
        while not self.is_ready():
            if not svc.running:
                raise ServiceError(f"{label}: the emulator exited before it became ready")
            if time.monotonic() > deadline:
                raise ServiceError(f"{label} didn't become ready within {self.timeout:.0f}s")
            time.sleep(0.1)

    def stop(self) -> None:
        """Stop the proxies, keep the final state (checks and reports read it after the run) and stop the emulator."""
        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None
        if self._service is None:
            return
        if self._service.running:
            try:
                self._final = self.dump()
            except Exception:  # an emulator that already died must still be stopped
                self._final = None
        final = self._final
        try:
            self._service.stop()
        finally:
            self._reset_runtime()
            self._final = final

    @property
    def running(self) -> bool:
        return self._service is not None and self._service.running

    @property
    def service(self) -> Service | None:
        """The running ``Container`` or ``Process`` (None outside a run)."""
        return self._service

    # -- addresses ------------------------------------------------------------------------------------------------
    def port(self, name: str = "port") -> int:
        """The emulator's host port ``name`` on 127.0.0.1."""
        if self._service is None:
            raise RuntimeError(f"{type(self).__name__} {self.name!r} isn't running; use it inside env.run()")
        try:
            return self._service.ports[name]
        except KeyError:
            raise KeyError(f"{type(self).__name__} {self.name!r} has no port {name!r} "
                           f"(ports: {', '.join(self._service.ports) or 'none'})") from None

    def url(self, name: str = "port") -> str:
        """``http://127.0.0.1:<port>`` of the emulator itself: for the adapter's own requests, which aren't logged."""
        return f"http://127.0.0.1:{self.port(name)}"

    def agent_port(self, name: str = "port") -> int:
        """The port agent code should use: the recording proxy's when there is one, else the emulator's."""
        proxy = self._proxies.get(name)
        return proxy.port if proxy is not None else self.port(name)

    def agent_url(self, name: str = "port", path: str = "") -> str:
        """The base URL agent code should use (hand it out in ``environ()``): requests through it are logged."""
        self.port(name)  # raises outside a run
        return f"http://127.0.0.1:{self.agent_port(name)}{path}"

    def environ(self) -> dict[str, str]:
        """``<NAME>_URL`` for the first HTTP port, through the recording proxy. Override it to hand out what the
        emulator's client libraries read (endpoint variables, fake credentials)."""
        if not self.running or not self.http_ports:
            return {}
        return {f"{self.name.upper()}_URL": self.agent_url(self.http_ports[0])}

    # -- talking to the emulator ----------------------------------------------------------------------------------
    def request(self, method: str, path: str, *, json: Any = None, body: bytes | None = None,
                headers: Mapping[str, str] | None = None, port: str = "port", timeout: float = 15.0) -> Response:
        """Send one HTTP request straight to the emulator (not through the proxy, so it isn't logged as something
        the agent did). HTTP errors come back as a ``Response``; an emulator that doesn't answer raises
        ``ServiceError``. ``json`` is sent as a JSON body."""
        h = dict(headers or {})
        data = body
        if json is not None:
            data = _json.dumps(json).encode()
            h.setdefault("Content-Type", "application/json")
        return http(method.upper(), self.url(port) + path, data, h, timeout)

    # -- recording ------------------------------------------------------------------------------------------------
    @property
    def recorder(self) -> Recorder | None:
        """This run's ``Recorder`` (None with ``record`` off or outside a run)."""
        return self._recorder

    def _need_recorder(self) -> Recorder:
        if self._recorder is None:
            raise RuntimeError("Start proxies from start_recording(), which runs only with record on")
        return self._recorder

    def record_http(self, port: str = "port", service: str | None = None,
                    summarize: Summarizer | None = None) -> HTTPProxy:
        """Put an HTTP recording proxy in front of ``port``; ``agent_url(port)`` then points at it."""
        proxy = self._need_recorder().http(self.url(port), service or (self.name if port == "port" else port),
                                           summarize or self.summarizer(port))
        self._proxies[port] = proxy
        return proxy

    def record_smtp(self, port: str = "smtp") -> SMTPProxy:
        """Put an SMTP recording proxy in front of ``port`` (each message is logged as ``smtp.send``)."""
        proxy = self._need_recorder().smtp(("127.0.0.1", self.port(port)))
        self._proxies[port] = proxy
        return proxy

    def record_postgres(self, port: str = "pg") -> PostgresProxy:
        """Put a Postgres-protocol recording proxy in front of ``port`` (each statement is logged)."""
        proxy = self._need_recorder().postgres(("127.0.0.1", self.port(port)))
        self._proxies[port] = proxy
        return proxy

    def _retarget_proxies(self) -> None:
        """After a restart the emulator has new host ports; the proxies (and so agent code's addresses) stay."""
        for name, proxy in self._proxies.items():
            proxy.target = self.url(name) if isinstance(proxy, HTTPProxy) else ("127.0.0.1", self.port(name))

    # -- tools, snapshots and state -------------------------------------------------------------------------------
    def call(self, tool: str, args: dict[str, Any] | None = None, actor: str = "agent", *,
             log_as: tuple[str, dict[str, Any]] | None = None) -> Any:
        out = super().call(tool, args, actor, log_as=log_as)
        td = self._tools.get(tool)
        if td is not None and td.mutating:  # remembered for the default snapshots, which replay them
            self._writes.append((tool, copy.deepcopy(dict(args or {})), actor))
        return out

    def snapshot(self) -> str:
        if not self.running:
            raise RuntimeError(f"{type(self).__name__} {self.name!r} isn't running")
        sid = super().snapshot()
        self._snaps[sid] = self.capture()
        return sid

    def restore(self, snapshot_id: str) -> None:
        if not self.running:
            raise RuntimeError(f"{type(self).__name__} {self.name!r} isn't running")
        super().restore(snapshot_id)
        self.restore_state(self._snaps[snapshot_id])

    def capture(self) -> Any:
        """Take a snapshot of the emulator; whatever it returns is given back to ``restore_state()``. Override both
        if the emulator can snapshot itself. The default notes how many mutating tool calls were made."""
        return _Replay(len(self._writes), self.read_state())

    def restore_state(self, snap: Any) -> None:
        """Bring the emulator back to ``snap`` (from ``capture()``). The default resets the emulator and makes again
        the mutating tool calls made before the snapshot. It warns if the state still differs, which happens when
        something else changed the emulator (agent code calling it directly): those changes can't be replayed."""
        if not isinstance(snap, _Replay):
            raise NotImplementedError(f"{type(self).__name__} overrides capture(), so it must override restore_state() too")
        replay, self._writes = self._writes[: snap.writes], []
        self.reset_emulator()
        for tool, args, actor in replay:
            td = self._tools[tool]
            parsed = td.args_model.model_validate(args)
            kwargs = {k: getattr(parsed, k) for k in type(parsed).model_fields}
            assert self._store is not None
            try:
                with self._store.transaction():
                    td.fn(self, State(self, actor), **kwargs) if td.is_method else td.fn(State(self, actor), **kwargs)
            except Exception as e:
                warnings.warn(f"{type(self).__name__} {self.name!r}: replaying {tool}({args}) failed: {e}", stacklevel=2)
            self._writes.append((tool, args, actor))
        if self.read_state() != snap.state:
            warnings.warn(f"{type(self).__name__} {self.name!r}: restore() couldn't bring back the exact state. Changes "
                          "made outside the adapter's tools (such as agent code calling the emulator directly) can't be "
                          "replayed; override capture() and restore_state() if the emulator can take snapshots",
                          stacklevel=2)

    def reset_emulator(self) -> None:
        """Bring the emulator back to how it was right after ``prepare()``. The default restarts it (on new host
        ports; the recording proxies keep theirs, so agent code's addresses still work) and runs ``prepare()``."""
        assert self._service is not None
        self._service.stop()
        self._start()
        self.prepare()
        self._retarget_proxies()

    def dump(self) -> dict[str, Any]:
        """The current state (``read_state()``) during the run; the final state after it stopped."""
        if self.running:
            return {**super().dump(), **self.read_state()}
        return copy.deepcopy(self._final) if self._final is not None else {}

    def state(self) -> EmulatorState:  # type: ignore[override]
        return EmulatorState(self.name, self.dump())

    def view(self) -> ViewSpec:
        return ViewSpec("table", {"mode": "emulator"})

    def describe(self) -> list[str]:
        lines = []
        for key, value in self.dump().items():
            lines.append(f"{key}: {len(value)}" if isinstance(value, (list, dict)) else f"{key}: {value}")
        return lines or ["(empty)"]
