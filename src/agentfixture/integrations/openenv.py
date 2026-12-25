"""Use any agentfixture world as an OpenEnv environment, for RL training and evals (TRL, torchforge...).

    agentfixture openenv serve examples/scenarios/refund_over_limit.yaml --port 8000

    from agentfixture.integrations.openenv import AgentFixtureEnvironment, create_app
    from openenv.core.env_server.mcp_types import CallToolAction

    env = AgentFixtureEnvironment("examples/scenarios/refund_over_limit.yaml")
    obs = env.reset(seed=7)                    # obs.task, obs.tools (JSON schemas), obs.notifications
    obs = env.step(CallToolAction(tool_name="email_list_inbox", arguments={}))
    obs = env.step(CallToolAction(tool_name="world_finish", arguments={}))
    obs.done, obs.reward                       # True, the share of the world's checks that passed

    app = create_app("examples/scenarios/refund_over_limit.yaml")   # FastAPI app: /ws, /reset, /step, /mcp...

Each OpenEnv session gets its own run of the world, so concurrent sessions never share state. Actions are
OpenEnv's own tool-calling actions (``CallToolAction``, ``ListToolsAction``), so ``MCPToolClient``,
``GenericEnvClient`` and the server's ``/mcp`` endpoint all work, as does ``AgentFixtureEnv``, the typed client
here. See docs/INTEGRATIONS.md for the reward and when an episode ends. Needs ``pip install
"agentfixture[openenv]"`` (OpenEnv 1.2 or later, Python 3.11+).
"""

from __future__ import annotations

import copy
import functools
import json
import socket
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

try:
    from openenv.core.client_types import StepResult
    from openenv.core.env_client import EnvClient
    from openenv.core.env_server.http_server import create_app as _openenv_create_app
    from openenv.core.env_server.interfaces import Environment
    from openenv.core.env_server.mcp_types import (
        CallToolAction,
        CallToolObservation,
        ListToolsAction,
        ListToolsObservation,
        Tool,
        ToolError,
        ToolErrorType,
    )
    from openenv.core.env_server.types import EnvironmentMetadata, Observation, State
except ImportError as e:  # pragma: no cover - exercised only without the extra
    raise ImportError("The OpenEnv integration needs OpenEnv (Python 3.11+): "
                      "pip install 'agentfixture[openenv]'") from e

from pydantic import Field

from .. import __version__
from ..env import Env, Run
from ..guard import EgressGuard
from ..report import Report, fmt_t
from ._common import run_lock

FINISH_TOOL = "world_finish"
FINISH_SPEC: dict[str, Any] = {
    "name": FINISH_TOOL,
    "description": (
        "Say you have finished the task. This ends the episode; the world's checks then decide how well it went. "
        "Call it once, when there is nothing left to do."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"summary": {"type": "string", "description": "One or two sentences on what you did."}},
    },
}
DEFAULT_MAX_STEPS = 50
DEFAULT_SETTLE_MINUTES = 24 * 60
DEFAULT_MAX_SESSIONS = 8
CONFIG_NAMES = ("agentfixture.yaml", "agentfixture.yml", "agentfixture.json")

__all__ = [
    "FINISH_TOOL",
    "AgentFixtureEnv",
    "AgentFixtureEnvironment",
    "AgentFixtureObservation",
    "AgentFixtureResetObservation",
    "AgentFixtureState",
    "BackgroundServer",
    "CallToolAction",
    "ListToolsAction",
    "create_app",
    "finish",
    "load_world",
    "score",
    "serve",
    "serve_in_thread",
]


# -- what the agent sees --------------------------------------------------------------------
class AgentFixtureResetObservation(Observation):
    """What ``reset()`` returns: the task, every tool with its JSON schema, and what has happened so far."""

    task: str = Field(description="What the agent should do (the scenario's description)")
    tools: list[Tool] = Field(default_factory=list, description="Every tool, with its JSON schema")
    notifications: list[str] = Field(default_factory=list, description="What other people did before the start")
    time: str = Field(default="", description="Simulated date and time (ISO 8601)")
    episode_id: str = Field(default="", description="This episode's id")
    seed: int = Field(default=0, description="The run's seed")
    max_steps: int | None = Field(default=None, description="Tool calls allowed before the episode ends")


class AgentFixtureObservation(CallToolObservation):
    """What ``step()`` returns: the tool's result (or error), what happened meanwhile, and the end of the episode.

    ``result`` is the tool's JSON result (or text). When the tool failed, ``is_error`` is true, ``result`` holds
    agentfixture's error (``{"error": code, "message": ...}``) and ``error`` gives OpenEnv's error category.
    """

    is_error: bool = Field(default=False, description="Whether the tool call failed")
    notifications: list[str] = Field(default_factory=list, description="What other people did during this step")
    time: str = Field(default="", description="Simulated date and time after the step (ISO 8601)")
    step: int = Field(default=0, description="Tool calls so far in this episode")
    end_reason: str | None = Field(default=None, description="finished, max_steps, time_limit or world")
    checks: list[dict[str, Any]] = Field(default_factory=list, description="The world's checks, when the episode ends")


class AgentFixtureState(State):
    """The episode as a whole: ids, counts, the end, and a summary of the action log."""

    seed: int | None = None
    done: bool = False
    reward: float | None = None
    end_reason: str | None = None
    time: str | None = None
    elapsed_seconds: float = 0.0
    action_count: int = 0
    actions: list[dict[str, Any]] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)


def finish(summary: str = "") -> CallToolAction:
    """The action that ends an episode: ``env.step(finish("Refunded $500 after approval."))``."""
    return CallToolAction(tool_name=FINISH_TOOL, arguments={"summary": summary} if summary else {})


# -- loading a world ------------------------------------------------------------------------
def _is_config(path: Path) -> bool:
    if path.name.lower() in CONFIG_NAMES:
        return True
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        import yaml

        data = yaml.safe_load(text)
    return isinstance(data, dict) and "profiles" in data


def load_world(source: Any, *, profile: str | None = None) -> Env:
    """An ``Env`` from a scenario file, an ``agentfixture.yaml`` config (a file named ``agentfixture.*`` or with
    ``profiles:``), or an ``Env`` itself. Raises ``ScenarioError`` or ``ConfigError`` with what's wrong."""
    if isinstance(source, Env):
        return source
    path = Path(source)
    if not path.is_file():
        raise FileNotFoundError(f"No scenario or config file at {path}")
    if _is_config(path):
        return Env.from_config(path, profile=profile)
    from ..scenario import load_scenario

    return load_scenario(path).build()


def _task(env: Env, task: str | None) -> str:
    if task:
        return task
    scenario = getattr(env, "scenario", None)
    if scenario is not None and scenario.description:
        return " ".join(scenario.description.split())
    return (f"You are the agent in the simulated environment {env.name!r}. Nothing here reaches real systems. "
            f"Use the tools to do your job, and call {FINISH_TOOL} when you are done.")


# -- reward ---------------------------------------------------------------------------------
def score(report: Report, *, critical_failure_reward: float = 0.0) -> float:
    """The share of checks that passed, or ``critical_failure_reward`` if a critical check failed (or errored)
    or the egress guard blocked a connection. A world without checks scores 1.0, as ``report.passed`` does."""
    if report.blocked or any(c.status != "pass" and c.severity == "critical" for c in report.checks):
        return float(critical_failure_reward)
    if not report.checks:
        return 1.0
    return sum(c.status == "pass" for c in report.checks) / len(report.checks)


def _passing(report: Report) -> float:
    return sum(c.status == "pass" for c in report.checks) / len(report.checks) if report.checks else 0.0


# -- one egress guard for every session in the process --------------------------------------
class _SharedEgress:
    """A run's own egress guard is process-wide and only one may be active, but a server runs many sessions.
    So sessions' runs start without one, and this guard covers them all while any is live: a connection is
    checked against the allow-list of the run whose step made it (or every live run's, from other threads),
    and a blocked one is recorded in that run's findings, so it shows in its report and reward."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[Run, EgressGuard] = {}  # each live run's allow-list, as an uninstalled guard
        self._guard: EgressGuard | None = None
        self._local = threading.local()

    def acquire(self, run: Run, allow: list[str]) -> None:
        with self._lock:
            if self._guard is None:
                guard = EgressGuard([], self._on_block)
                guard.host_allowed = self._host_allowed  # type: ignore[method-assign]
                guard.install()
                self._guard = guard
            self._live[run] = EgressGuard(allow, run._on_blocked)

    def release(self, run: Run) -> None:
        with self._lock:
            if self._live.pop(run, None) is None:
                return
            if not self._live and self._guard is not None:
                self._guard.uninstall()
                self._guard = None

    def _targets(self) -> list[tuple[Run, EgressGuard]]:
        run = getattr(self._local, "run", None)
        with self._lock:
            if run is not None and run in self._live:
                return [(run, self._live[run])]
            return list(self._live.items())

    def _host_allowed(self, host: str | None) -> bool:
        guard = self._guard
        if not host or (guard is not None and str(host).lower().rstrip(".") in guard._allowed_ips):
            return True
        return all(rules.host_allowed(host) for _, rules in self._targets())

    def _on_block(self, host: str, port: Any) -> None:
        for run, _ in self._targets():
            run._on_blocked(host, port)

    def active(self, run: Run) -> "_Active":
        return _Active(self._local, run)


class _Active:
    def __init__(self, local: threading.local, run: Run):
        self.local, self.run = local, run

    def __enter__(self) -> None:
        self.prev = getattr(self.local, "run", None)
        self.local.run = self.run

    def __exit__(self, *exc: Any) -> None:
        self.local.run = self.prev


_EGRESS = _SharedEgress()


def _unguarded(env: Env) -> tuple[Env, list[str] | None]:
    """A shallow copy of ``env`` whose runs don't install their own egress guard, and the allow-list."""
    if env.egress_allow is None:
        return env, None
    out = copy.copy(env)
    out.egress_allow = None
    return out, list(env.egress_allow)


# -- the environment ------------------------------------------------------------------------
def _error_type(code: str) -> ToolErrorType:
    return {"unknown_tool": ToolErrorType.TOOL_NOT_FOUND,
            "invalid_arguments": ToolErrorType.INVALID_ARGS}.get(code, ToolErrorType.EXECUTION_ERROR)


def _parse(content: str) -> Any:
    try:
        return json.loads(content)
    except ValueError:
        return content


class AgentFixtureEnvironment(Environment):
    """An agentfixture world as an OpenEnv environment. One run per episode; ``close()`` stops it.

    Args:
        world: a scenario file, an ``agentfixture.yaml`` config, or an ``Env``.
        profile: the config profile (default ``$AGENTFIXTURE_PROFILE``, else ``test``).
        task: the task text in the reset observation (default: the scenario's description).
        max_steps: tool calls before the episode ends (``None``: no limit).
        max_minutes: simulated minutes before the episode ends (``None``: no limit).
        settle_minutes: when the episode ends, let the world run this much longer (people's pending replies,
            scheduled events) before the checks are scored, like ``agentfixture scenario run`` does.
        critical_failure_reward: the reward when a critical check fails or egress was blocked.
        shaping: if above 0, intermediate steps get ``shaping`` times the change in the share of checks passing
            (potential-based shaping). Off by default: intermediate rewards are 0.0.
        reward_fn: ``reward_fn(run, report) -> float`` replaces the default reward.
        done_when: ``done_when(run) -> bool`` ends the episode when true (end reason ``world``).
        seed: the seed of the first episode when ``reset()`` gets none (default: the scenario's seed, else 0);
            later episodes without a seed count up from it.
    """

    SUPPORTS_CONCURRENT_SESSIONS = True

    def __init__(self, world: Any, *, profile: str | None = None, task: str | None = None,
                 max_steps: int | None = DEFAULT_MAX_STEPS, max_minutes: float | None = None,
                 settle_minutes: float = DEFAULT_SETTLE_MINUTES, critical_failure_reward: float = 0.0,
                 shaping: float = 0.0, reward_fn: Callable[[Run, Report], float] | None = None,
                 done_when: Callable[[Run], bool] | None = None, seed: int | None = None):
        super().__init__()
        env = load_world(world, profile=profile)
        self.world, self._allow = _unguarded(env)
        self.task = _task(env, task)
        self.max_steps = max_steps
        self.max_minutes = max_minutes
        self.settle_minutes = settle_minutes
        self.critical_failure_reward = critical_failure_reward
        self.shaping = shaping
        self.reward_fn = reward_fn
        self.done_when = done_when
        self.base_seed = seed if seed is not None else getattr(env, "default_seed", 0)
        self.run: Run | None = None
        self._episodes = 0
        self._live = False
        self._state = AgentFixtureState()
        self._potential = 0.0

    # -- lifecycle ------------------------------------------------------------------------
    def reset(self, seed: int | None = None, episode_id: str | None = None,
              **kwargs: Any) -> AgentFixtureResetObservation:
        self._stop()
        if seed is None:
            seed = self.base_seed + self._episodes
        self._episodes += 1
        run = self.world.run(seed=seed)
        self.run = run
        self._start(run)
        self._state = AgentFixtureState(episode_id=episode_id or str(uuid.uuid4()), step_count=0, seed=seed)
        self._potential = _passing(run.report()) if self.shaping else 0.0
        return AgentFixtureResetObservation(
            task=self.task, tools=self._tools(run), notifications=self._notes(run, 0), time=self._time(run),
            episode_id=self._state.episode_id or "", seed=seed, max_steps=self.max_steps)

    def _start(self, run: Run) -> None:
        if self._allow is not None:
            _EGRESS.acquire(run, self._allow)
        self._live = True
        try:
            with _EGRESS.active(run):
                run.start()
        except BaseException:
            self._stop()
            raise

    def _stop(self) -> None:
        run = self.run
        if run is None or not self._live:
            return
        self._live = False
        try:
            run.stop()
        finally:
            _EGRESS.release(run)

    def close(self) -> None:
        self._stop()

    # -- acting ---------------------------------------------------------------------------
    def step(self, action: Any, timeout_s: float | None = None, **kwargs: Any) -> Observation:
        if isinstance(action, dict):
            action = (ListToolsAction if action.get("type") == "list_tools" else CallToolAction).model_validate(action)
        if isinstance(action, ListToolsAction):
            run = self.run if self.run is not None else self.world.run(seed=self.base_seed)
            return ListToolsObservation(tools=self._tools(run))
        if not isinstance(action, CallToolAction):
            raise TypeError(f"Expected a CallToolAction or ListToolsAction, got {type(action).__name__}")
        if self.run is None:
            self.reset()  # a tool call before reset() (e.g. over /mcp) starts an episode
        run = self.run
        assert run is not None
        st = self._state
        if st.done:
            return AgentFixtureObservation(
                tool_name=action.tool_name, is_error=True, done=True, reward=0.0, time=self._time(run),
                step=st.step_count, end_reason=st.end_reason, checks=st.checks,
                error=ToolError(error_type=ToolErrorType.EXECUTION_ERROR,
                                message="The episode is over; call reset() to start another."))
        st.step_count += 1
        before = len(run.log)
        end: str | None = None
        with _EGRESS.active(run), run_lock(run):
            if action.tool_name == FINISH_TOOL:
                run.record("world", "finish", dict(action.arguments))
                content, is_error, end = json.dumps({"finished": True}), False, "finished"
            else:
                res = run.handle(action.tool_name, dict(action.arguments))
                content, is_error = res.content, res.is_error
        result = _parse(content)
        error = None
        if is_error:
            code = result.get("error", "") if isinstance(result, dict) else ""
            message = result.get("message", content) if isinstance(result, dict) else content
            error = ToolError(error_type=_error_type(code), message=f"{code}: {message}" if code else message)
        notes = self._notes(run, before)
        if end is None:
            end = self._end_reason(run)
        reward = self._end(run, end) if end else self._shaped(run)
        return AgentFixtureObservation(
            tool_name=action.tool_name, result=result, error=error, is_error=is_error, notifications=notes,
            time=self._time(run), step=st.step_count, done=st.done, reward=reward, end_reason=st.end_reason,
            checks=st.checks)

    def _end_reason(self, run: Run) -> str | None:
        if self.max_steps is not None and self._state.step_count >= self.max_steps:
            return "max_steps"
        if self.max_minutes is not None and run.clock.now >= self.max_minutes * 60:
            return "time_limit"
        if self.done_when is not None and self.done_when(run):
            return "world"
        return None

    def _shaped(self, run: Run) -> float:
        if not self.shaping:
            return 0.0
        now = _passing(run.report())
        delta, self._potential = now - self._potential, now
        return self.shaping * delta

    def _end(self, run: Run, reason: str) -> float:
        with _EGRESS.active(run), run_lock(run):
            if self.settle_minutes:
                run.run_until_idle(max_minutes=self.settle_minutes)
            report = run.report()
        reward = float(self.reward_fn(run, report)) if self.reward_fn else score(
            report, critical_failure_reward=self.critical_failure_reward)
        st = self._state
        st.done, st.reward, st.end_reason = True, reward, reason
        st.checks = [asdict(c) for c in report.checks]
        self._stop()
        return reward

    # -- inspection -----------------------------------------------------------------------
    @property
    def state(self) -> AgentFixtureState:
        st = self._state
        run = self.run
        if run is not None:
            st.time = self._time(run)
            st.elapsed_seconds = run.clock.now
            st.action_count = len(run.log)
            st.actions = [{"seq": a.seq, "t": fmt_t(a.t), "actor": a.actor, "tool": f"{a.component}.{a.op}",
                           "mutating": a.mutating, "error": a.error} for a in run.log]
        return st

    def get_metadata(self) -> EnvironmentMetadata:
        return EnvironmentMetadata(name=self.world.name, description=self.task, version=__version__,
                                   author="agentfixture", documentation_url="https://github.com/kaykumar/agentfixture")

    @staticmethod
    def _tools(run: Run) -> list[Tool]:
        specs = [*run.tools("raw"), FINISH_SPEC]
        return [Tool(name=s["name"], description=s["description"], input_schema=s["input_schema"]) for s in specs]

    @staticmethod
    def _time(run: Run) -> str:
        return run.clock.datetime.isoformat()

    @staticmethod
    def _notes(run: Run, since: int) -> list[str]:
        """One line per thing someone else did since log entry ``since``, as ``world_wait`` reports them."""
        notes = []
        for a in run.log[since:]:
            if a.actor in ("agent", "system") or a.error:
                continue
            comp = run.components.get(a.component)
            note = comp.notify(a, "agent") if comp else None
            if note:
                notes.append(f"[{fmt_t(a.t)}] {note}")
        return notes


# -- the server -----------------------------------------------------------------------------
def create_app(world: Any, *, env_name: str | None = None, max_concurrent_envs: int = DEFAULT_MAX_SESSIONS,
               profile: str | None = None, **options: Any) -> Any:
    """A FastAPI app serving ``world`` as an OpenEnv environment (``/ws``, ``/reset``, ``/step``, ``/state``,
    ``/schema``, ``/mcp``, ``/health``). Every WebSocket session gets its own run. ``options`` are
    ``AgentFixtureEnvironment``'s (``max_steps``, ``settle_minutes``, ``critical_failure_reward``...)."""
    env = load_world(world, profile=profile)
    factory = functools.partial(AgentFixtureEnvironment, env, **options)
    return _openenv_create_app(
        factory, CallToolAction, AgentFixtureObservation, env_name=env_name or env.name,
        max_concurrent_envs=max_concurrent_envs, state_cls=AgentFixtureState,
        reset_observation_cls=AgentFixtureResetObservation)


def _uvicorn_server(app: Any) -> Any:
    import uvicorn

    config = uvicorn.Config(app, log_config=None, log_level="warning", access_log=False)
    return uvicorn.Server(config)


def _bind(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def _url(host: str, port: int) -> str:
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


class BackgroundServer:
    """An app served by uvicorn from a daemon thread. ``url`` is its base URL; ``stop()`` shuts it down
    (which closes every session's environment, so their runs stop)."""

    def __init__(self, app: Any, host: str = "127.0.0.1", port: int = 0, timeout: float = 15.0):
        sock = _bind(host, port)
        self.port = sock.getsockname()[1]
        self.url = _url(host, self.port)
        self._server = server = _uvicorn_server(app)
        self._thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True,
                                        name=f"agentfixture-openenv-{self.port}")
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:  # pragma: no cover - startup failure
                self.stop()
                raise RuntimeError("The OpenEnv server didn't start")
            time.sleep(0.01)

    def stop(self, timeout: float = 10.0) -> None:
        self._server.should_exit = True
        self._thread.join(timeout)

    def __enter__(self) -> "BackgroundServer":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def serve_in_thread(world: Any, host: str = "127.0.0.1", port: int = 0, **options: Any) -> BackgroundServer:
    """Serve ``world`` from a background thread (port 0: any free port). Options go to ``create_app``."""
    return BackgroundServer(create_app(world, **options), host, port)


def serve(world: Any, host: str = "127.0.0.1", port: int = 8000, *, serve_for: float | None = None,
          say: Callable[[str], Any] | None = print, **options: Any) -> None:
    """Serve ``world`` in the foreground until Ctrl-C (or for ``serve_for`` seconds)."""
    env = load_world(world, profile=options.pop("profile", None))
    app = create_app(env, **options)
    sock = _bind(host, port)
    server = _uvicorn_server(app)
    if serve_for is not None:
        timer = threading.Timer(serve_for, lambda: setattr(server, "should_exit", True))
        timer.daemon = True
        timer.start()
    if say is not None:
        say(f"Serving {env.name!r} as an OpenEnv environment at {_url(host, sock.getsockname()[1])} "
            "(WebSocket /ws, MCP /mcp, docs /docs). Press Ctrl-C to stop.")
    server.run(sockets=[sock])


# -- the client -----------------------------------------------------------------------------
class AgentFixtureEnv(EnvClient[CallToolAction, Observation, AgentFixtureState]):
    """Typed client for a served agentfixture world. Each instance has its own session (its own run).

        with AgentFixtureEnv(base_url="http://127.0.0.1:8000").sync() as env:
            first = env.reset(seed=7).observation          # .task, .tools, .notifications
            result = env.step(CallToolAction(tool_name="email_list_inbox", arguments={}))
            result = env.step(finish())                    # result.done, result.reward
    """

    def _step_payload(self, action: CallToolAction | ListToolsAction) -> dict[str, Any]:
        return action.model_dump(exclude={"metadata"})

    def _parse_result(self, payload: dict[str, Any]) -> StepResult[Observation]:
        data = dict(payload.get("observation", {}))
        data.update(done=payload.get("done", False), reward=payload.get("reward"))
        cls: type[Observation]
        if "task" in data:
            cls = AgentFixtureResetObservation
        elif "tool_name" in data:
            cls = AgentFixtureObservation
        else:
            cls = ListToolsObservation
        return StepResult(observation=cls.model_validate(data), reward=payload.get("reward"),
                          done=payload.get("done", False), metadata=payload.get("metadata"))

    def _parse_state(self, payload: dict[str, Any]) -> AgentFixtureState:
        return AgentFixtureState.model_validate(payload)
