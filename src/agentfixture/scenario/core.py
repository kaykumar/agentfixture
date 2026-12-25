"""``Scenario``: a loaded scenario file that builds an ``Env`` and wires its events and checks into runs."""

from __future__ import annotations

import difflib
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable

from .. import humans as h
from ..env import Env, EnvBuilder, Run
from ..humans import LLM, Ctx, Human, Scripted, Silent
from ..sdk.component import Component
from ..spec import Event
from .expr import Expr, ExprError, Scope
from .loader import Loc, Problem, ScenarioError, format_for, format_loc, parse_text, validate_data
from .model import ActionSpec, EventSpec, PersonSpec, RuleSpec, ScenarioSpec, TriggerSpec

Responder = Callable[[str], str]


class _System:
    """The actor for timed events that aren't done by a person."""

    handle = "system"
    name = "System"
    actor = "system"


def check_scope(run: Run) -> Scope:
    """Names a check expression can use: every component, ``actions``, ``direct`` and ``now``."""

    def lookup(name: str) -> Any:
        if name == "actions":
            return run.actions
        if name == "direct":
            return run.direct
        if name == "now":
            return run.clock.now
        if name in run.components:
            return run[name]
        raise KeyError(name)

    return Scope(lookup, lambda n: n in ("actions", "direct", "now") or n in run.components)


def event_scope(event: Event) -> Scope:
    """Names a rule's ``if`` can use: the event's data (``text``, ``author``, ``channel``...) and ``event``."""
    fields = {"type": event.type, "component": event.component, "actor": event.actor, "t": event.t}

    def lookup(name: str) -> Any:
        if name == "event":
            return event
        if name in event.data:
            return event.data[name]
        return fields.get(name)

    return Scope(lookup, lambda n: True)


def _action(a: ActionSpec) -> Callable[[Ctx], Any]:
    if a.reply is not None:
        return h.reply(a.reply)
    if a.post is not None:
        return h.post(a.post.channel, a.post.text, a.post.component)
    if a.send_dm is not None:
        return h.send_dm(a.send_dm.to, a.send_dm.text, a.send_dm.component)
    if a.send_email is not None:
        return h.send_email(a.send_email.to, a.send_email.subject, a.send_email.body, a.send_email.component)
    assert a.call is not None
    return h.call(a.call.component, a.call.tool, **a.call.args)


def _trigger(t: TriggerSpec) -> Any:
    if t.mentioned:
        return h.mentioned()
    if t.dm:
        return h.dm()
    if t.email is not None:
        return h.email(t.email.subject_contains)
    if t.message is not None:
        return h.message(t.message.channel, t.message.contains)
    if t.event is not None:
        return h.on_event(t.event.type, **t.event.match)
    assert t.at is not None
    return h.at(t.at)


def _condition(expr: Expr) -> Callable[[Event], bool]:
    return lambda event: expr.truthy(event_scope(event))


def _fire(run: Run, ev: EventSpec) -> None:
    actor: Any = _System() if ev.as_ == "system" else run.humans[ev.as_.lower()]
    _action(ev)(Ctx(actor, run, None))


def _check(expr: Expr, run: Run) -> bool:
    return expr.truthy(check_scope(run))


class ScenarioEnv(Env):
    """An ``Env`` built from a scenario: every run it makes has the scenario's events and checks."""

    def __init__(self, builder: EnvBuilder, scenario: "Scenario"):
        super().__init__(builder)
        self.scenario = scenario
        self.default_seed = scenario.seed

    def run(self, seed: int | None = None) -> "ScenarioRun":
        return ScenarioRun(self, self.default_seed if seed is None else seed)


class ScenarioRun(Run):
    """A ``Run`` whose scenario events are scheduled and checks registered (again after ``reset()``)."""

    env: ScenarioEnv

    def __init__(self, env: ScenarioEnv, seed: int = 0):
        super().__init__(env, seed)
        env.scenario.apply(self)

    def reset(self) -> None:
        super().reset()
        self._agentfixture_scenario = None
        self.env.scenario.apply(self)
        self.advance(0)


class Scenario:
    """A validated scenario. ``build()`` makes the ``Env``; runs from it carry the events and checks."""

    def __init__(self, spec: ScenarioSpec, exprs: dict[Loc, Expr], *, source: str = "<scenario>",
                 lines: dict[Loc, int] | None = None, path: Path | None = None):
        self.spec = spec
        self.source = source
        self.path = path
        self._exprs = exprs
        self._lines = lines or {}

    # -- construction ------------------------------------------------------
    @classmethod
    def from_dict(cls, data: Any, *, source: str = "<scenario>", lines: dict[Loc, int] | None = None,
                  path: Path | None = None) -> "Scenario":
        spec, exprs = validate_data(data, source, lines or {})
        if spec.name is None:
            spec.name = path.stem if path is not None else "scenario"
        return cls(spec, exprs, source=source, lines=lines, path=path)

    @classmethod
    def from_text(cls, text: str, format: str = "yaml", *, source: str = "<scenario>") -> "Scenario":
        data, lines = parse_text(text, format, source)
        return cls.from_dict(data, source=source, lines=lines)

    # -- info ----------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.spec.name or "scenario"

    @property
    def description(self) -> str:
        return self.spec.description

    @property
    def seed(self) -> int:
        return self.spec.seed

    def check_labels(self) -> list[tuple[str, str, str]]:
        """``(id, label, severity)`` for each check, in order."""
        return [(c.id or f"check-{i + 1}", c.name or c.id or c.expr, c.severity) for i, c in enumerate(self.spec.checks)]

    def __repr__(self) -> str:
        s = self.spec
        return (f"<Scenario {self.name!r} components={list(s.components)} people={len(s.people)} "
                f"events={len(s.events)} checks={len(s.checks)}>")

    # -- errors --------------------------------------------------------------
    def _line(self, loc: Loc) -> int | None:
        while loc:
            if loc in self._lines:
                return self._lines[loc]
            loc = loc[:-1]
        return None

    def _problem(self, loc: Loc, message: str) -> Problem:
        return Problem(format_loc(loc), message, self._line(loc))

    # -- building ------------------------------------------------------------
    def _components(self, problems: list[Problem]) -> list[Component]:
        from ..registry import get

        built: list[Component] = []
        for key, cs in self.spec.components.items():
            reg = cs.component or key
            loc: Loc = ("components", key, "component") if cs.component else ("components", key)
            try:
                cls = get(reg)
            except (LookupError, ImportError) as e:
                problems.append(self._problem(loc, str(e).strip("\"'")))
                continue
            kwargs = {"name": key, **cs.options}
            if cs.seed is not None:
                kwargs["seed"] = cs.seed
            try:
                built.append(cls(**kwargs))
            except Exception as e:  # constructor errors: unknown options, bad values
                problems.append(self._problem(("components", key), f"can't create {reg!r}: {e}"))
        return built

    def _check_action(self, loc: Loc, a: ActionSpec, comps: dict[str, Component], problems: list[Problem]) -> None:
        if a.call is not None:
            comp = comps.get(a.call.component)
            if comp is not None and a.call.tool not in comp.tool_names():
                names = comp.tool_names()
                close = difflib.get_close_matches(a.call.tool, names, n=1)
                hint = f" Did you mean {close[0]!r}?" if close else ""
                problems.append(self._problem((*loc, "call", "tool"), f"{a.call.component!r} has no tool "
                                              f"{a.call.tool!r}.{hint} Tools: {', '.join(names)}"))
            return
        kind = {"post": "chat", "send_dm": "chat", "send_email": "email"}.get(a.kind)
        if kind and a.component_ref() is None and not any(c.kind == kind for c in comps.values()):
            problems.append(self._problem((*loc, a.kind), f"{a.kind} needs {'an' if kind == 'email' else 'a'} {kind} component, and this scenario "
                                                          f"has none (add one, or set 'component')"))

    def _rule(self, loc: Loc, rule: RuleSpec, behaviour: Scripted) -> None:
        cond = self._exprs.get((*loc, "if"))
        behaviour.on(_trigger(rule.when), [_action(a) for a in rule.do],
                     when=_condition(cond) if cond is not None else None, once=rule.once, latency=rule.latency)

    def _person(self, i: int, p: PersonSpec, llm: Responder | None, problems: list[Problem]) -> Human:
        behaviour: Any
        if p.mode == "llm":
            if llm is None:
                problems.append(self._problem(("people", i, "mode"), f"{p.name} is played by a model (mode: llm); "
                                              "pass llm=your_function to build(), or --llm module:function"))
            triggers = None
            if p.respond_to is not None:
                triggers = [{"mentioned": h.mentioned, "dm": h.dm, "email": h.email}[t]() for t in p.respond_to]
            kw: dict[str, Any] = {"latency": p.latency} if p.latency is not None else {}
            behaviour = LLM(llm or (lambda prompt: "SKIP"), persona=p.persona, goal=p.goal, knows=p.knows,
                            triggers=triggers, max_replies=p.max_replies, **kw)
        elif p.mode == "scripted":
            behaviour = Scripted(latency=p.latency) if p.latency is not None else Scripted()
            for j, rule in enumerate(p.rules):
                self._rule(("people", i, "rules", j), rule, behaviour)
        else:
            behaviour = Silent()
        return Human(p.name, handle=p.handle, role=p.role, email=p.email, behaviour=behaviour)

    def build(self, *, llm: Responder | None = None, allow_hosts: Iterable[str] = ()) -> ScenarioEnv:
        """Make the ``Env``. ``llm`` plays people with ``mode: llm``; ``allow_hosts`` extends the egress allow-list."""
        s = self.spec
        problems: list[Problem] = []
        comps = {c.name: c for c in self._components(problems)}
        people = [self._person(i, p, llm, problems) for i, p in enumerate(s.people)]
        if len(comps) == len(s.components):
            for i, p in enumerate(s.people):
                for j, rule in enumerate(p.rules):
                    for k, a in enumerate(rule.do):
                        self._check_action(("people", i, "rules", j, "do", k), a, comps, problems)
            for i, ev in enumerate(s.events):
                self._check_action(("events", i), ev, comps, problems)
        if problems:
            raise ScenarioError(self.source, problems)

        b = Env.builder(self.name).with_(*comps.values()).with_humans(*people)
        allow = s.egress_allow()
        if allow is not None:
            b.deny_egress(allow=[*allow, *allow_hosts])
        if s.tick is not None:
            b.tick(s.tick)
        if s.start is not None:
            b.starting_at(s.start)
        if s.credentials is not None:
            b.credentials(s.credentials.mode, allow=s.credentials.allow)
        if s.agent is not None:
            b.agent(s.agent.name, role=s.agent.role, email=s.agent.email)
        return ScenarioEnv(b, self)

    def validate(self) -> ScenarioEnv:
        """Check everything ``build()`` would (components, tools, references) without running anything."""
        return self.build(llm=lambda prompt: "SKIP")

    # -- runs ------------------------------------------------------------------
    def apply(self, run: Run) -> Run:
        """Schedule this scenario's timed events and register its checks on ``run``. Safe to call twice."""
        if getattr(run, "_agentfixture_scenario", None) is self:
            return run
        for i, ev in enumerate(self.spec.events):
            run.schedule_at(ev.at, partial(_fire, run, ev), f"scenario event {i + 1}: {ev.as_} {ev.kind}")
        for i, (_cid, label, severity) in enumerate(self.check_labels()):
            run.check(partial(_check, self._exprs[("checks", i, "expr")], run), label, severity=severity)
        run._agentfixture_scenario = self  # type: ignore[attr-defined]
        return run


def load_scenario(path: str | Path) -> Scenario:
    """Load and validate a scenario file (``.yaml``, ``.yml`` or ``.json``). Raises ``ScenarioError``."""
    p = Path(path)
    fmt = format_for(p)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise ScenarioError(str(p), [Problem("", f"can't read the file: {e.strerror or e}")]) from None
    data, lines = parse_text(text, fmt, str(p))
    return Scenario.from_dict(data, source=str(p), lines=lines, path=p)


__all__ = ["ExprError", "Scenario", "ScenarioEnv", "ScenarioError", "ScenarioRun", "check_scope", "load_scenario"]
