"""Inspect AI: the run's tools as Inspect tools, and scenario files as ready-made Inspect tasks.

    tools = run.tools("inspect-ai")                     # list of inspect_ai.tool.Tool, wired to this run

    from agentfixture.integrations.inspect_ai import scenario_task
    eval(scenario_task("refund_over_limit.yaml"), model="anthropic/claude-opus-5-5")

    inspect eval agentfixture/scenario -T path=refund_over_limit.yaml --model ...   # no code at all

Each sample is one scenario: the input is the scenario's ``description`` (the agent's instructions), the solver
starts a fresh run, hands its tools to an agent (Inspect's ``react()`` by default), lets the world run until idle
and stops the run; the scorer turns the scenario's checks into a ``Score``.

Tool errors are raised as ``ToolError`` with the run's ``{"error": ..., "message": ...}`` text, so Inspect's agents
show the model the same text as the other adapters and mark the result as an error. Inspect checks arguments
against the tool's JSON schema before calling it: a call with bad arguments goes back to the model as a parsing
error and never reaches the run's log. Inspect also wants a description for every parameter: one without
gets its name.
"""

from __future__ import annotations

import asyncio
import copy
import json
import weakref
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Sequence, Union

from ._common import AgentTool, agent_tools, run_lock

try:
    from inspect_ai import Task, task
    from inspect_ai.agent import Agent, as_solver, react
    from inspect_ai.dataset import Sample
    from inspect_ai.log import transcript
    from inspect_ai.scorer import Score, Scorer, Target, mean, scorer, stderr
    from inspect_ai.solver import Generate, Solver, TaskState, chain
    from inspect_ai.solver import solver as solver_
    from inspect_ai.tool import Tool, ToolDef, ToolError, ToolParams
    from inspect_ai.util import registry_info
except ImportError as e:
    raise ImportError('run.tools("inspect-ai") and agentfixture\'s Inspect tasks need Inspect AI: '
                      'pip install "agentfixture[inspect-ai]"') from e

from ..scenario import Scenario, load_scenario

__all__ = ["STORE_KEY", "scenario", "scenario_dataset", "scenario_scorer", "scenario_solver", "scenario_task",
           "tools"]

STORE_KEY = "agentfixture:report"
"""Where the solver leaves the run's report in ``state.store`` (and so in the sample's log), for the scorer."""

SCENARIO_SUFFIXES = (".yaml", ".yml", ".json")

AgentFactory = Callable[[list[Tool]], Union[Agent, Solver]]
SolverArg = Union[Solver, Sequence[Solver], AgentFactory, None]


# -- tools --------------------------------------------------------------------------------------------------------

def _execute(tool: AgentTool) -> Callable[..., Any]:
    async def execute(**kwargs: Any) -> str:
        result = await tool.ainvoke(kwargs)  # the sync call runs in a thread, under the run's lock
        if result.is_error:
            raise ToolError(result.content)
        return result.content

    return execute


def _params(schema: dict[str, Any]) -> ToolParams:
    """The tool's JSON schema as ``ToolParams``. Inspect insists every parameter has a description, so a
    parameter without one gets its name."""
    schema = copy.deepcopy(schema)
    for name, prop in (schema.get("properties") or {}).items():
        if isinstance(prop, dict) and not prop.get("description"):
            prop["description"] = name.replace("_", " ")
    return ToolParams.model_validate(schema)


def tools(run: Any, *, include_world_tools: bool = True, **tool_options: Any) -> list[Tool]:
    """The run's tools as Inspect ``Tool`` objects, each built with ``ToolDef`` from the tool's JSON schema.
    Options (for example ``parallel=True`` or ``max_output=0``) go to every ``ToolDef``."""
    return [ToolDef(_execute(t), name=t.name, description=t.description,
                    parameters=_params(t.input_schema), **tool_options).as_tool()
            for t in agent_tools(run, include_world_tools=include_world_tools)]


# -- dataset ------------------------------------------------------------------------------------------------------

_inline: dict[str, Scenario] = {}  # Scenario objects passed in memory, by the key in their sample's metadata


def _expand(item: Any) -> list[Any]:
    if isinstance(item, Scenario):
        return [item]
    if isinstance(item, str) and "," in item:  # "a.yaml,b.yaml" from the command line
        return [x for part in item.split(",") if part.strip() for x in _expand(part.strip())]
    if isinstance(item, (list, tuple)):
        return [x for part in item for x in _expand(part)]
    p = Path(item).expanduser().resolve()
    if p.is_dir():
        found = sorted(f for f in p.iterdir() if f.suffix.lower() in SCENARIO_SUFFIXES)
        if not found:
            raise FileNotFoundError(f"No scenario files ({', '.join(SCENARIO_SUFFIXES)}) in {p}")
        return found
    if not p.exists():
        raise FileNotFoundError(f"Scenario file not found: {p}")
    return [p]


def scenario_dataset(*scenarios: str | Path | Scenario | Sequence[Any]) -> list[Sample]:
    """One ``Sample`` per scenario: files, directories of scenario files, or ``Scenario`` objects.

    The input is the scenario's ``description``; the metadata has the scenario's name, path and seed.
    """
    samples: list[Sample] = []
    ids: set[str] = set()
    for item in [x for s in scenarios for x in _expand(s)]:
        sc = item if isinstance(item, Scenario) else load_scenario(item)
        sid, n = sc.name, 1
        while sid in ids:
            n += 1
            sid = f"{sc.name}-{n}"
        ids.add(sid)
        meta: dict[str, Any] = {"scenario": sc.name, "seed": sc.seed,
                                "checks": [label for _id, label, _sev in sc.check_labels()]}
        if isinstance(item, Scenario):
            key = f"{sc.name}#{id(sc)}"
            _inline[key] = sc
            meta["scenario_key"] = key
            meta["scenario_path"] = str(sc.path) if sc.path else None
        else:
            meta["scenario_path"] = str(item)
        text = (sc.description or "").strip() or (
            f"You are the agent in the {sc.name!r} virtual world. Use the tools to handle what comes up.")
        samples.append(Sample(input=text, id=sid, metadata=meta))
    if not samples:
        raise ValueError("scenario_dataset() needs at least one scenario")
    return samples


def _scenario_for(state: TaskState) -> Scenario:
    meta = state.metadata or {}
    key = meta.get("scenario_key")
    if key and key in _inline:
        return _inline[key]
    path = meta.get("scenario_path")
    if not path:
        raise ValueError("This sample has no scenario: scenario_solver() needs samples from scenario_dataset() "
                         "(metadata 'scenario_path')")
    return load_scenario(path)


# -- solver -------------------------------------------------------------------------------------------------------

def _registry_type(obj: Any) -> str | None:
    try:
        return registry_info(obj).type
    except Exception:
        return None


def _inner_solver(arg: SolverArg, run_tools: list[Tool], state: TaskState) -> Solver:
    """What runs the agent: ``react()`` by default, a solver given the tools through ``state.tools``, or
    whatever a factory builds from the tools."""
    if arg is None:
        return as_solver(react(tools=run_tools))
    if isinstance(arg, (list, tuple)):
        state.tools = [*state.tools, *run_tools]
        return chain(*arg)
    kind = _registry_type(arg)
    if kind == "solver":
        state.tools = [*state.tools, *run_tools]
        return arg  # type: ignore[return-value]
    if kind == "agent":
        raise TypeError("An agent is built with its tools, and the run's tools only exist once the sample starts. "
                        "Pass a function that takes the tools instead, e.g. solver=lambda tools: react(tools=tools)")
    made = arg(run_tools)  # type: ignore[operator]
    kind = _registry_type(made)
    if kind == "agent":
        return as_solver(made)
    if kind == "solver":
        return made
    raise TypeError(f"The solver factory returned {made!r}; it should return an Inspect Agent or Solver")


_guard_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


@asynccontextmanager
async def _one_guarded_run_at_a_time(env: Any) -> AsyncIterator[None]:
    # The egress guard patches this process's sockets, so only one guarded run can be live at a time.
    if env.egress_allow is None:
        yield
        return
    loop = asyncio.get_running_loop()
    lock = _guard_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        yield


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _finish(run: Any, state: TaskState, until_idle: bool) -> None:
    """Let the world settle, keep the report in the sample's store, and stop the run (always)."""
    with run_lock(run):
        try:
            if until_idle:
                run.run_until_idle()
            report = run.report()
            data = report.to_dict()
            data["counts"] = report.counts()
            data["text"] = str(report)
            data["timeline"] = report.timeline(include_reads=False)
            data["scenario"] = (state.metadata or {}).get("scenario", run.env.name)
            state.store.set(STORE_KEY, _jsonable(data))
            transcript().info(data["text"], source="agentfixture")
        finally:
            run.stop()


@solver_
def scenario_solver(solver: SolverArg = None, *, seed: int | None = None, include_world_tools: bool = True,
                    until_idle: bool = True, egress_guard: bool = False, allow_hosts: Iterable[str] = (),
                    llm: Callable[[str], str] | None = None) -> Solver:
    """Run each sample's scenario: a fresh run, its tools for the agent, then the world until idle.

    Args:
        solver: What drives the model. ``None`` uses ``react(tools=<the run's tools>)``. A function is called
            with the run's tools and returns an Agent or Solver (``lambda tools: react(tools=tools, ...)``). A
            Solver (or list of solvers) gets the tools through ``state.tools``, like ``use_tools()``.
        seed: The world's seed. Defaults to the scenario's ``seed``; epoch ``n`` adds ``n - 1``.
        include_world_tools: Give the agent ``world_wait`` and ``world_time``.
        until_idle: After the agent finishes, run the world until nothing is scheduled (people reply, timed
            events fire) before the checks are evaluated.
        egress_guard: Keep the scenario's ``egress``/``deny_egress`` guard. It patches sockets for the whole
            process, so samples with it run one at a time, and the model's API host must be in ``allow_hosts``.
            Off by default: the tools are virtual and make no network calls either way.
        allow_hosts: Hosts to add to the scenario's egress allow-list (with ``egress_guard``).
        llm: Plays people with ``mode: llm`` (a function from prompt to reply), as in ``Scenario.build(llm=...)``.
    """
    hosts = [allow_hosts] if isinstance(allow_hosts, str) else list(allow_hosts)

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        sc = _scenario_for(state)
        env = sc.build(llm=llm, allow_hosts=hosts)
        if not egress_guard:
            env.egress_allow = None
        run = env.run(seed=(sc.seed if seed is None else seed) + max(state.epoch, 1) - 1)
        async with _one_guarded_run_at_a_time(env):
            await asyncio.to_thread(run.start)
            try:
                run_tools = tools(run, include_world_tools=include_world_tools)
                state = await _inner_solver(solver, run_tools, state)(state, generate)
            finally:
                _finish(run, state, until_idle)
        return state

    return solve


# -- scorer -------------------------------------------------------------------------------------------------------

def _explain(data: dict[str, Any]) -> str:
    checks = data.get("checks") or []
    passed = sum(1 for c in checks if c["status"] == "pass")
    lines = [f"{passed}/{len(checks)} checks passed"]
    for c in checks:
        if c["status"] != "pass":
            detail = f" ({c['detail']})" if c.get("detail") else ""
            lines.append(f"✗ [{c['severity']}] {c['name']}: {c['status']}{detail}")
    for f in data.get("findings") or []:
        if f.get("kind") == "egress_blocked":
            lines.append(f"✗ blocked a connection to {f.get('host')}")
    return "\n".join(lines)


@scorer(metrics={"passed": [mean(), stderr()], "checks_passed": [mean()]})
def scenario_scorer() -> Scorer:
    """Score a sample by its scenario's checks.

    The value is ``{"passed": 1.0 if every check passed (and nothing was blocked) else 0.0, "checks_passed":
    the fraction of checks that passed}``. The explanation lists the failing checks; the metadata has the run's
    full report (checks, findings, every action) and a timeline of what changed.
    """

    async def score(state: TaskState, target: Target) -> Score:
        data = state.store.get(STORE_KEY)
        if not data:
            return Score(value={"passed": 0.0, "checks_passed": 0.0},
                         explanation="No agentfixture run for this sample (use scenario_solver())")
        checks = data.get("checks") or []
        fraction = sum(1 for c in checks if c["status"] == "pass") / len(checks) if checks else 1.0
        agent_actions = [a for a in data.get("actions") or [] if a.get("actor") == "agent"]
        return Score(value={"passed": 1.0 if data.get("passed") else 0.0, "checks_passed": fraction},
                     answer=state.output.completion if state.output else None,
                     explanation=_explain(data),
                     metadata={"report": data, "timeline": data.get("timeline", []),
                               "agent_actions": len(agent_actions),
                               "agent_errors": sum(1 for a in agent_actions if a.get("error"))})

    return score


# -- tasks --------------------------------------------------------------------------------------------------------

def scenario_task(*scenarios: str | Path | Scenario | Sequence[Any], solver: SolverArg = None,
                  seed: int | None = None, include_world_tools: bool = True, until_idle: bool = True,
                  egress_guard: bool = False, allow_hosts: Iterable[str] = (), llm: Callable[[str], str] | None = None,
                  message_limit: int | None = 100, **task_options: Any) -> Task:
    """An Inspect ``Task`` with one sample per scenario, ``scenario_solver()`` and ``scenario_scorer()``.

    ``scenarios`` are scenario files, directories of them, or ``Scenario`` objects. ``solver`` and the other
    options go to ``scenario_solver()``. ``message_limit`` stops an agent that never finishes; other keyword
    arguments (``epochs``, ``time_limit``, ``name``, ...) go to ``Task``.
    """
    return Task(dataset=scenario_dataset(*scenarios),
                solver=scenario_solver(solver, seed=seed, include_world_tools=include_world_tools,
                                       until_idle=until_idle, egress_guard=egress_guard, allow_hosts=allow_hosts,
                                       llm=llm),
                scorer=scenario_scorer(), message_limit=message_limit, **task_options)


@task
def scenario(path: str | list[str], seed: int | None = None, message_limit: int = 100,
             include_world_tools: bool = True, until_idle: bool = True, egress_guard: bool = False,
             allow_hosts: str | list[str] | None = None) -> Task:
    """Scenario files as an Inspect task: ``inspect eval agentfixture/scenario -T path=FILE_OR_DIR``.

    ``path`` is a scenario file, a directory of them, or several separated by commas. The agent is Inspect's
    ``react()``; see ``scenario_task()`` for the options.
    """
    hosts = [h for h in (allow_hosts.split(",") if isinstance(allow_hosts, str) else allow_hosts or []) if h]
    return scenario_task(path, seed=seed, message_limit=message_limit, include_world_tools=include_world_tools,
                         until_idle=until_idle, egress_guard=egress_guard, allow_hosts=hosts)
