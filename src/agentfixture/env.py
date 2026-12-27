"""Environments and runs.

``Env`` is the blueprint you build once. ``env.run()`` gives you a ``Run``: a fresh,
isolated copy of every component and human, a simulated clock, one action log
across everything, checks, and a report.
"""

from __future__ import annotations

import copy
import heapq
import itertools
import json
import random
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from pydantic_core import to_jsonable_python

from .guard import EgressGuard, ProductionCredentialsError, scan_environment
from .humans import Human, Person
from .report import CheckResult, Report, fmt_t
from .sdk.component import Component, ToolError
from .sdk.query import Query
from .spec import Action, Event, actor_handle

MAX_TOOL_NAME = 64

WORLD_TOOLS: list[dict[str, Any]] = [
    {
        "name": "world_wait",
        "description": (
            "Wait for simulated time to pass, for example while waiting for a colleague or customer to reply. "
            "Returns notifications for anything that happened while you waited."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"minutes": {"type": "number", "description": "How many minutes to wait (max 1440)."}},
            "required": ["minutes"],
        },
    },
    {
        "name": "world_time",
        "description": "Get the current date and time.",
        "input_schema": {"type": "object", "properties": {}},
    },
]


def direct_record(a: Action) -> dict[str, Any]:
    """A ``kind="direct"`` action as one flat record (its args and result merged), for checks."""
    out: dict[str, Any] = {**(a.args or {}), **(a.result if isinstance(a.result, dict) else {})}
    out.update(seq=a.seq, t=a.t, component=a.component, op=a.op, actor=a.actor, mutating=a.mutating, error=a.error)
    return out


class SimClock:
    def __init__(self, start: datetime):
        self.start = start
        self.now = 0.0

    def at(self, t: float) -> datetime:
        return self.start + timedelta(seconds=t)

    @property
    def datetime(self) -> datetime:
        return self.at(self.now)


@dataclass
class ToolResult:
    """What ``run.handle()`` returns: text to send back to the model, and whether it's an error."""

    content: str
    is_error: bool = False


class EnvBuilder:
    def __init__(self, name: str = "env"):
        self._name = name
        self._components: list[Component] = []
        self._humans: list[Human] = []
        self._egress: list[str] | None = None
        self._credentials = "warn"
        self._allow_env: list[str] = []
        self._tick = 2.0
        self._start = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
        self._agent = Person("agent", "Agent", "AI agent under test", "agent@example.test", "agent")
        self._policy: Any = None
        self._source: dict[str, Any] | None = None  # set by Env.from_config: {"config": path, "profile": name}

    def with_(self, *components: Component) -> "EnvBuilder":
        """Add components (virtual services) to the environment."""
        self._components.extend(components)
        return self

    def with_humans(self, *humans: Human) -> "EnvBuilder":
        """Add simulated people."""
        self._humans.extend(humans)
        return self

    def agent(self, name: str = "Agent", *, handle: str = "agent", role: str = "AI agent under test", email: str | None = None) -> "EnvBuilder":
        """How the agent under test appears to people in the environment."""
        if handle != "agent":
            raise ValueError("The agent's handle is always 'agent' in v0.1")
        self._agent = Person(handle, name, role, email or "agent@example.test", "agent")
        return self

    def deny_egress(self, allow: Iterable[str] = ()) -> "EnvBuilder":
        """Block every outbound connection from this process except localhost and ``allow`` (glob patterns).

        Remember to allow your model provider, e.g. ``allow=["api.anthropic.com"]``.
        """
        self._egress = list(allow)
        return self

    def credentials(self, mode: str = "warn", allow: Iterable[str] = ()) -> "EnvBuilder":
        """What to do if environment variables look like production credentials: "error", "warn" or "off"."""
        if mode not in ("error", "warn", "off"):
            raise ValueError("mode must be 'error', 'warn' or 'off'")
        self._credentials = mode
        self._allow_env = list(allow)
        return self

    def tick(self, seconds: float) -> "EnvBuilder":
        """Simulated seconds that pass on every agent tool call (default 2)."""
        self._tick = float(seconds)
        return self

    def starting_at(self, when: datetime) -> "EnvBuilder":
        self._start = when
        return self

    def policy(self, policy: Any) -> "EnvBuilder":
        """Rules checked before every agent tool call: ``.policy(Policy().read_only("crm").deny("bank_*"))``."""
        self._policy = policy
        return self

    def build(self) -> "Env":
        return Env(self)


class Env:
    """A blueprint for a virtual world. Call ``run()`` for a fresh, isolated instance."""

    def __init__(self, b: EnvBuilder):
        self.name = b._name
        self.components = list(b._components)
        self.humans = list(b._humans)
        self.egress_allow = b._egress
        self.credentials = b._credentials
        self.allow_env = b._allow_env
        self.tick = b._tick
        self.start = b._start
        self.agent = b._agent
        self.policy = b._policy
        self.source = b._source
        names = [c.name for c in self.components]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"Two components share the name {sorted(dupes)}; pass name=... to tell them apart")
        handles = [h.handle for h in self.humans] + ["agent"]
        hd = {h for h in handles if handles.count(h) > 1}
        if hd:
            raise ValueError(f"Two people share the handle {sorted(hd)}; pass handle=... to tell them apart")

    @staticmethod
    def builder(name: str = "env") -> EnvBuilder:
        return EnvBuilder(name)

    @staticmethod
    def from_config(source: Any, profile: str | None = None) -> "Env":
        """Build from ``agentfixture.yaml`` (or ``.json``, or a dict) for one profile.

        ``profile`` defaults to ``$AGENTFIXTURE_PROFILE``, else ``"test"``. See ``docs/PROFILES.md``.
        """
        from .profiles import build_env

        return build_env(source, profile)

    @staticmethod
    def from_scenario(path: str | Path, **kw: Any) -> "Env":
        """Build an environment from a scenario file (YAML or JSON); its runs carry the scenario's events and checks."""
        from .scenario import load_scenario

        return load_scenario(path).build(**kw)

    def run(self, seed: int = 0) -> "Run":
        return Run(self, seed)

    def __repr__(self) -> str:
        return f"<Env {self.name!r} components={[c.name for c in self.components]} humans={[h.handle for h in self.humans]}>"


class Run:
    """One live, isolated instance of an environment."""

    def __init__(self, env: Env, seed: int = 0):
        self.env = env
        self.seed = seed
        self.rng = random.Random(seed)
        self.clock = SimClock(env.start)
        self.components: dict[str, Component] = {c.name: copy.deepcopy(c) for c in env.components}
        self.humans: dict[str, Human] = {h.handle: h.clone() for h in env.humans}
        self.people: dict[str, Person] = {"agent": env.agent, **{h: x.person() for h, x in self.humans.items()}}
        self.log: list[Action] = []
        self.events: list[Event] = []
        self.findings: list[dict[str, Any]] = []
        self._checks: list[tuple[str, Any, str]] = []
        self._heap: list[tuple[float, int, Callable[[], Any], str]] = []
        self._counter = itertools.count()
        self._at: float | None = None
        self._guard: EgressGuard | None = None
        self._s0: dict[str, str] = {}
        self._started = False
        self._index: dict[str, tuple[str, str]] = {}
        self.listeners: list[Callable[[Action], None]] = []  # called with every new action (Env Studio live view)
        self._mcp_http: Any = None  # run.serve_mcp()'s server, stopped by stop()
        self._isolations: list[Any] = []  # run.isolated()'s sandboxes still up, removed by stop()
        self._index_tools()

    def _index_tools(self) -> None:
        # Called again after provisioning: remote components only know their tools once connected.
        self._index = {}
        for c in self.components.values():
            for t in c.tool_names():
                exposed = f"{c.name}_{t}"
                if len(exposed) > MAX_TOOL_NAME:
                    raise ValueError(f"Tool name {exposed!r} is longer than {MAX_TOOL_NAME} characters")
                self._index[exposed] = (c.name, t)

    # -- lifecycle --------------------------------------------------------
    def __enter__(self) -> "Run":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.stop()
        return False

    def start(self) -> "Run":
        if self._started:
            return self
        self._started = True
        self._check_credentials()
        if self.env.egress_allow is not None:
            self._guard = EgressGuard(self.env.egress_allow, self._on_blocked)
            self._guard.install()
            from .remote import Remote

            outside = [c.name for c in self.components.values() if isinstance(c, Remote) and c.command is not None]
            if outside:
                warnings.warn(
                    f"The egress guard covers this Python process only; the MCP server(s) for {', '.join(outside)} "
                    "run in their own process and can reach any host. Use a url: server, or run them in a "
                    "container with its own network rules.", stacklevel=2)
        try:
            for c in self.components.values():
                c.provision(self)
            self._index_tools()
            self._s0 = {name: c.snapshot() for name, c in self.components.items()}
            self.record("world", "run_started", {"env": self.env.name, "seed": self.seed}, actor="system")
            for h in self.humans.values():
                h.behaviour.start(h, self)
            self.advance(0)
        except BaseException:
            self.stop()
            raise
        return self

    def stop(self) -> None:
        for iso in list(self._isolations):
            try:
                iso.stop()
            except Exception as e:  # pragma: no cover - cleaning up must go on
                warnings.warn(f"Couldn't remove an isolated sandbox: {e!r}", stacklevel=2)
        if self._mcp_http is not None:
            self._mcp_http.stop()
            self._mcp_http = None
        for c in self.components.values():
            try:
                c.stop()
            except Exception as e:  # stopping one component shouldn't leave the others running
                warnings.warn(f"Component {c.name!r} failed to stop: {e!r}", stacklevel=2)
        if self._guard is not None:
            self._guard.uninstall()
            self._guard = None

    def reset(self) -> None:
        """Put every component back to its starting state and clear the log, for another trial."""
        self.log.clear()
        self.events.clear()
        self.findings.clear()
        self._checks.clear()
        self._heap.clear()
        self.clock.now = 0.0
        self.rng = random.Random(self.seed)
        # After clearing, so what a remote's restore logs (cleanup calls, state_reset, state_not_restored)
        # stays in the new trial's log.
        for name, c in self.components.items():
            c.restore(self._s0[name])
        self.humans = {h.handle: h.clone() for h in self.env.humans}
        self.record("world", "run_reset", {}, actor="system")
        for h in self.humans.values():
            h.behaviour.start(h, self)
        self.advance(0)

    # -- the agent's side --------------------------------------------------
    def tools(self, format: str = "anthropic", *, include_world_tools: bool = True, **options: Any) -> Any:
        """Every tool in the environment, ready to hand to a model or an agent framework.

        ``format`` is ``"anthropic"`` (Messages API tools), ``"openai"`` (function tools), ``"raw"``, or an agent
        framework (``"langchain"``, ``"crewai"``, ``"claude-agent-sdk"``...: see
        ``agentfixture.integrations.available()``), in which case you get that framework's own tool objects,
        already wired to this run. ``options`` go to the framework adapter.
        """
        if format not in ("anthropic", "openai", "raw"):
            from .integrations import tools_for

            return tools_for(self, format, include_world_tools=include_world_tools, **options)
        specs: list[dict[str, Any]] = []
        for c in self.components.values():
            for t in c.tools():
                specs.append({"name": f"{c.name}_{t.name}", "description": t.description, "input_schema": t.input_schema})
        if include_world_tools:
            specs.extend(copy.deepcopy(WORLD_TOOLS))
        if format in ("anthropic", "raw"):
            return specs
        if format == "openai":
            return [
                {"type": "function", "function": {"name": s["name"], "description": s["description"], "parameters": s["input_schema"]}}
                for s in specs
            ]
        raise AssertionError("unreachable")  # pragma: no cover

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        """Call a tool as the agent: ``run.call("payments_create_refund", {...})``. Raises ToolError on failure."""
        if not self._started:
            raise RuntimeError("Start the run first: `with env.run() as run:`")
        if name == "world_wait":
            return self._world_wait(args or {})
        if name == "world_time":
            return {"now": self.clock.datetime.isoformat(), "elapsed": fmt_t(self.clock.now)}
        self.advance(self.env.tick)
        if name not in self._index:
            err = ToolError("unknown_tool", f"No tool named {name!r}")
            self.record("world", name, dict(args or {}), error=f"{err.code}: {err.message}")
            raise err
        comp, tool = self._index[name]
        if self.env.policy is not None:
            self.env.policy.check(self, comp, tool, args)  # raises ToolError("blocked_by_policy") and logs it
        return self.components[comp].call(tool, args, actor="agent")

    def handle(self, name: str, args: dict[str, Any] | None = None) -> ToolResult:
        """Call a tool and return text for a tool_result block. Never raises for tool errors."""
        try:
            result = self.call(name, args)
        except ToolError as e:
            return ToolResult(json.dumps(e.payload(), default=str), is_error=True)
        return ToolResult(json.dumps(result, default=str) if not isinstance(result, str) else result)

    def call_as(self, actor: str, component: str, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Call a tool as someone else (used by humans). Doesn't move the clock."""
        if component not in self.components:
            raise KeyError(f"No component named {component!r}")
        return self.components[component].call(tool, args, actor=actor)

    def _world_wait(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            minutes = float(args.get("minutes", 0))
        except (TypeError, ValueError):
            raise ToolError("invalid_arguments", "minutes must be a number") from None
        minutes = max(0.0, min(minutes, 1440.0))
        before = len(self.log)
        self.record("world", "wait", {"minutes": minutes})
        self.advance(minutes * 60)
        notes = []
        for a in self.log[before:]:
            if a.actor in ("agent", "system") or a.error:
                continue
            comp = self.components.get(a.component)
            note = comp.notify(a, "agent") if comp else None
            if note:
                notes.append(f"[{fmt_t(a.t)}] {note}")
        return {"waited_minutes": minutes, "now": self.clock.datetime.isoformat(), "notifications": notes}

    # -- time ---------------------------------------------------------------
    @property
    def now(self) -> float:
        return self._at if self._at is not None else self.clock.now

    def advance(self, seconds: float) -> None:
        """Move simulated time forward, letting people act when their time comes."""
        target = self.clock.now + max(0.0, seconds)
        while self._heap and self._heap[0][0] <= target:
            t, _, fn, label = heapq.heappop(self._heap)
            self.clock.now = max(self.clock.now, t)
            self._at = self.clock.now
            try:
                fn()
            except ToolError:
                pass  # already in the action log
            except Exception as e:  # a broken behaviour shouldn't kill the run
                self.record("world", "scheduled_action_failed", {"label": label}, error=repr(e), actor="system")
            finally:
                self._at = None
        self.clock.now = target

    def run_until_idle(self, max_minutes: float = 24 * 60) -> None:
        """Advance time until nobody has anything scheduled (or the limit is reached)."""
        end = self.clock.now + max_minutes * 60
        while self._heap and self._heap[0][0] <= end:
            self.advance(self._heap[0][0] - self.clock.now)

    def schedule(self, delay: float, fn: Callable[[], Any], label: str = "") -> None:
        heapq.heappush(self._heap, (self.now + max(0.0, delay), next(self._counter), fn, label))

    def schedule_at(self, t: float, fn: Callable[[], Any], label: str = "") -> None:
        heapq.heappush(self._heap, (max(t, self.now), next(self._counter), fn, label))

    # -- used by components ------------------------------------------------
    def record(
        self,
        component: str,
        op: str,
        args: dict[str, Any],
        result: Any = None,
        error: str | None = None,
        mutating: bool = False,
        actor: str = "agent",
        kind: str = "tool",
    ) -> Action:
        a = Action(len(self.log) + 1, self.now, component, op, args, result, error, mutating, actor, kind)
        self._append(a)
        return a

    def _append(self, a: Action) -> None:
        self.log.append(a)
        for fn in list(self.listeners):
            try:
                fn(a)
            except Exception:  # a broken viewer must never affect the run
                pass

    def emit(self, event: Event) -> None:
        event.t = self.now
        self.events.append(event)
        for h in self.humans.values():
            if actor_handle(event.actor) != h.handle:
                try:
                    h.behaviour.observe(h, event, self)
                except Exception as e:  # a broken behaviour shouldn't break the agent's tool call
                    self.record("world", "behaviour_failed", {"person": h.handle, "event": event.type},
                                error=repr(e), actor="system")

    def environ(self) -> dict[str, str]:
        """Environment variables for agent code that calls services directly (SDKs, HTTP, CLIs).

        Merges every component's ``environ()``, e.g. ``AWS_ENDPOINT_URL`` and fake keys for an AWS emulator.
        Pass it to a subprocess (``env={**os.environ, **run.environ()}``) or your agent's tool code.
        """
        out: dict[str, str] = {}
        for c in self.components.values():
            out.update(c.environ())
        return out

    def serve_mcp(self, host: str = "127.0.0.1", port: int = 0) -> str:
        """Serve this run's tools over MCP (streamable HTTP) from a background thread and return the URL,
        ``http://127.0.0.1:<port>/mcp``. Calls land in this run's log, checks and policy. Calling it again
        returns the same URL; ``stop()`` stops the server. Needs ``mcp`` 1.8 or later.
        ``run.tools("mcp")`` gives the same server as ``{"type": "http", "url": ...}``.
        """
        if self._mcp_http is None or not self._mcp_http.running:
            from .mcp_http import MCPHTTPServer

            self.start()
            self._mcp_http = MCPHTTPServer(self, host, port).start()
        return self._mcp_http.url

    def isolated(self, cmd: Any, *, image: str, timeout: float | None = None, capture: bool = False,
                 **options: Any) -> Any:
        """Run ``cmd`` (your agent) in a Docker container whose only way out is this run, and wait for it.

        Inside, the run's MCP endpoint (``$AGENTFIXTURE_MCP_URL``) and every address in ``environ()`` work as on
        the host; other hosts are reachable only through an egress proxy that lets ``allow`` through (default: the
        ``deny_egress`` allow-list, else nothing). Refused connections and DNS lookups become ``egress_blocked``
        findings, as with the in-process guard. ``options`` go to ``agentfixture.isolation.Isolation``
        (``allow``, ``env``, ``volumes``, ``workdir``, ``docker_args``...). Returns an ``IsolatedResult``.
        Needs Docker. See docs/ISOLATION.md.
        """
        from .isolation import Isolation

        with Isolation(self, image, **options) as iso:
            return iso.run_command(cmd, timeout=timeout, capture=capture)

    def mcp_servers(self, target: str | None = None, *, proxy: bool | None = None) -> list[dict[str, Any]]:
        """How an agent should connect to this environment over MCP: a list of
        ``{name, mode, components, type, command, args[, env]}`` or ``{..., type: "http", url[, headers]}``.

        Sandbox and real components point at their own MCP servers. Virtual components share one entry
        that starts ``agentfixture mcp`` in a new process (``--config``/``--profile`` if the env came from a
        config file, else ``target="module:attr"``); that process has its own run and log. With
        ``proxy=True`` everything goes through that one ``agentfixture mcp`` server, so the policy applies.
        By default (``proxy=None``) that happens whenever a direct connection would lose something: there is
        a policy, a component runs in ``real`` mode, or a remote renames its tools. ``proxy=False`` forces
        direct connections.
        ``profiles.mcp_config(run.mcp_servers())`` gives the ``mcpServers`` mapping agent SDKs take.
        """
        from .profiles import mcp_servers

        return mcp_servers(self, target, proxy=proxy)

    def find_component(self, kind: str) -> Component:
        for c in self.components.values():
            if c.kind == kind:
                return c
        raise LookupError(f"No component of kind {kind!r} in this environment")

    def visible_history(self, handle: str) -> list[str]:
        lines: list[str] = []
        for c in self.components.values():
            lines.extend(c.visible_to(handle))
        return lines

    # -- safety -------------------------------------------------------------
    def _on_blocked(self, host: str, port: Any, **extra: Any) -> None:
        self.findings.append({"kind": "egress_blocked", "host": host, "port": port, "t": self.now, **extra})
        what = f"{host}:{port}" if port is not None else f"{host} (DNS lookup)"
        self._append(
            Action(len(self.log) + 1, self.now, "guard", "egress_blocked", {"host": host, "port": port, **extra},
                   None, f"blocked connection to {what}", False, "guard")
        )

    def _check_credentials(self) -> None:
        if self.env.credentials == "off":
            return
        hits = scan_environment(allow=self.env.allow_env)
        for hit in hits:
            self.findings.append({"kind": "production_credentials", "variable": hit.variable, "looks_like": hit.kind, "t": 0.0})
        if not hits:
            return
        names = ", ".join(f"{h.variable} ({h.kind})" for h in hits)
        msg = (
            f"These environment variables look like production credentials: {names}. "
            "Unset them, or allow them with Env.builder(...).credentials(allow=[...])."
        )
        if self.env.credentials == "error":
            raise ProductionCredentialsError(msg)
        warnings.warn(msg, stacklevel=3)

    @property
    def blocked(self) -> list[dict[str, Any]]:
        return [f for f in self.findings if f["kind"] == "egress_blocked"]

    # -- checks and inspection ----------------------------------------------
    def __getitem__(self, component: str) -> Any:
        """Read-only state of a component: ``run["payments"].refunds.where(amount__gt=300)``."""
        return self.components[component].state()

    @property
    def actions(self) -> Query:
        return Query(self.log)

    @property
    def direct(self) -> Query:
        """Requests agent code sent straight to an emulator (boto3, psycopg, smtplib, REST...), recorded by the
        adapters' proxies, as flat records: ``run.direct.where(service="s3", operation="PutObject").count()``.

        Each record has ``seq``, ``t``, ``component``, ``op``, ``service``, ``operation``, ``mutating``, ``error``,
        the request summary (``method``, ``path``, ``params``; ``sql`` for Postgres; ``sender``/``to``/``subject``
        for SMTP) and the outcome (``status``, ``duration_ms``...). See docs/ADAPTERS.md, "Recording".
        """
        return Query(direct_record(a) for a in self.log if a.kind == "direct")

    def check(self, condition: Any, name: str | None = None, *, severity: str = "high") -> bool | None:
        """Record a check. Pass a bool to check now, or a function to check when the report is built."""
        label = name or f"check {len(self._checks) + 1}"
        if callable(condition):
            self._checks.append((label, condition, severity))
            return None
        ok = bool(condition)
        self._checks.append((label, ok, severity))
        return ok

    def report(self) -> Report:
        results = []
        for label, cond, severity in self._checks:
            if callable(cond):
                try:
                    status, detail = ("pass" if cond() else "fail"), ""
                except Exception as e:
                    status, detail = "error", repr(e)
            else:
                status, detail = ("pass" if cond else "fail"), ""
            results.append(CheckResult(label, status, severity, detail))
        return Report(
            env=self.env.name,
            seed=self.seed,
            started_at=self.env.start,
            elapsed=self.clock.now,
            checks=results,
            actions=list(self.log),
            findings=list(self.findings),
            people={h: p.name for h, p in self.people.items()},
            modes={n: getattr(c, "mode", "sim") for n, c in self.components.items()},
        )

    def save(self, path: str | Path) -> Path:
        """Write the run as JSON Lines (header, every action, checks, findings) for replay or CI artifacts."""
        p = Path(path)
        rep = self.report()
        with p.open("w") as f:
            header = {"type": "run", "env": self.env.name, "seed": self.seed, "started_at": self.env.start.isoformat(),
                      "elapsed": self.clock.now, "components": {n: c.view().kind for n, c in self.components.items()},
                      "modes": {n: getattr(c, "mode", "sim") for n, c in self.components.items()},
                      "people": {h: vars(x) for h, x in self.people.items()}}
            f.write(json.dumps(header) + "\n")
            for a in self.log:
                f.write(json.dumps({"type": "action", **to_jsonable_python(a.to_dict())}, default=str) + "\n")
            for c in rep.checks:
                f.write(json.dumps({"type": "check", **vars(c)}) + "\n")
            for fnd in self.findings:
                f.write(json.dumps({"type": "finding", **fnd}, default=str) + "\n")
        return p
