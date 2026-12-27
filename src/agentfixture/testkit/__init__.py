"""Conformance checks every component should pass. Use it in a component's tests:

    from agentfixture.testkit import conformance
    from my_package import MyComponent

    def test_conformance():
        conformance(MyComponent())

Adapters can test their container mode without Docker with ``agentfixture.testkit.fake_docker``.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..env import Env, MAX_TOOL_NAME
from ..humans import Human
from ..sdk.component import Component, ToolError

_TOOL_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


@dataclass
class ConformanceResult:
    component: str
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def __str__(self) -> str:
        lines = [f"conformance: {self.component}: {'OK' if self.ok else 'FAILED'}"]
        lines += [f"  ✗ {p}" for p in self.problems]
        lines += [f"  · {n}" for n in self.notes]
        return "\n".join(lines)


def _norm(d: Any) -> str:
    return json.dumps(d, sort_keys=True, default=str)


def conformance(
    component: Component,
    examples: Iterable[tuple[str, dict[str, Any]]] | None = None,
    *,
    people: Iterable[Human] = (),
    raise_on_failure: bool = True,
) -> ConformanceResult:
    """Check the component contract: schemas, lifecycle, snapshot/restore, action log, isolation, no egress."""
    res = ConformanceResult(component.name)
    exs = list(examples if examples is not None else component.examples)

    # 1. tool definitions
    specs = component.tools()
    if not specs:
        res.problems.append("component exposes no tools")
    for t in specs:
        exposed = f"{component.name}_{t.name}"
        if not _TOOL_RE.match(exposed) or len(exposed) > MAX_TOOL_NAME:
            res.problems.append(f"tool name {exposed!r} isn't valid for model APIs (letters, digits, _ and -, max 64)")
        if not t.description or len(t.description) < 10:
            res.problems.append(f"tool {t.name!r} needs a real description (models read it to decide what to do)")
        if t.input_schema.get("type") != "object":
            res.problems.append(f"tool {t.name!r} input schema must be a JSON object schema")
    if not exs:
        res.notes.append("no examples given, so snapshot/restore and action-log checks only ran on seed data")

    def env() -> Env:
        return Env.builder(f"conformance-{component.name}").with_(copy.deepcopy(component)).with_humans(*people).deny_egress().build()

    # 2-5. lifecycle, action log, mutation honesty, restore, egress
    with env().run(seed=1) as run:
        comp = run.components[component.name]
        initial = _norm(comp.dump())
        snap = comp.snapshot()
        for tool, args in exs:
            before = _norm(comp.dump())
            n = len(run.log)
            try:
                run.call(f"{component.name}_{tool}", args)
            except ToolError as e:
                res.problems.append(f"example {tool}({args}) failed: {e}")
                continue
            after = _norm(comp.dump())
            logged = [a for a in run.log[n:] if a.component == component.name and a.op == tool]
            if len(logged) != 1:
                res.problems.append(f"{tool}: expected exactly 1 action-log entry, found {len(logged)}")
                continue
            spec = next((t for t in specs if t.name == tool), None)
            if before != after and spec is not None and not spec.mutating:
                res.problems.append(f"{tool} changed state but isn't declared mutating=True")
            if before != after and not logged[0].mutating:
                res.problems.append(f"{tool} changed state but its action wasn't marked mutating")
        comp.restore(snap)
        if _norm(comp.dump()) != initial:
            res.problems.append("restore() didn't bring the state back to the snapshot")
        if run.blocked:
            res.problems.append(f"component tried to reach the network: {run.blocked}")
        changed = initial != _norm(comp.dump())

    # isolation: a fresh run must not see anything from the previous one
    with env().run(seed=1) as run2:
        if _norm(run2.components[component.name].dump()) != initial:
            res.problems.append("a new run started with state left over from a previous run")
    _ = changed

    if raise_on_failure and res.problems:
        raise AssertionError(str(res))
    return res
