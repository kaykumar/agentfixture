"""Reading scenario files (YAML or JSON) and turning problems into readable errors."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from pydantic import ValidationError

from ..humans import _default_handle
from .expr import LITERAL_NAMES, Expr, ExprError, compile_expr
from .model import ScenarioSpec

YAML_HINT = "Reading YAML scenarios needs PyYAML: pip install 'agentfixture[yaml]' (JSON scenarios work without it)"
RESERVED_NAMES = {"actions", "direct", "now", *LITERAL_NAMES}
CHECK_NAMES = ("actions", "direct", "now")
_COMPONENT_NAME = re.compile(r"^[a-z][a-z0-9_]*$")

Loc = tuple[Any, ...]


@dataclass
class Problem:
    """One thing wrong with a scenario: where (path and line) and what."""

    path: str
    message: str
    line: int | None = None


class ScenarioError(ValueError):
    """A scenario file that can't be loaded or built. ``problems`` lists every issue found."""

    def __init__(self, source: str, problems: list[Problem]):
        self.source = source
        self.problems = problems
        super().__init__(str(self))

    def __str__(self) -> str:
        def one(p: Problem) -> str:
            where = self.source + (f":{p.line}" if p.line else "")
            return f"{where}: {p.path + ': ' if p.path else ''}{p.message}"

        if len(self.problems) == 1:
            return one(self.problems[0])
        lines = [f"{self.source}: {len(self.problems)} problems"]
        lines += [f"  {one(p)}" for p in self.problems]
        return "\n".join(lines)


def format_loc(loc: Iterable[Any]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + str(part)
    return out


# ---------------------------------------------------------------------------
# Parsing text, keeping line numbers
# ---------------------------------------------------------------------------


def _yaml() -> Any:
    try:
        import yaml
    except ImportError:
        return None
    return yaml


def _yaml_lines(yaml: Any, text: str) -> dict[Loc, int]:
    """Map every path in a YAML document to the line it starts on."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    lines: dict[Loc, int] = {}
    if root is None:
        return lines
    seen: set[int] = set()
    stack: list[tuple[Loc, Any, int]] = [((), root, root.start_mark.line + 1)]
    while stack and len(lines) < 100_000:
        path, node, line = stack.pop()
        lines.setdefault(path, line)
        if id(node) in seen:  # aliases point at nodes we've walked already
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                key = k.value if isinstance(k, yaml.ScalarNode) else str(k.value)
                stack.append(((*path, key), v, k.start_mark.line + 1))
        elif isinstance(node, yaml.SequenceNode):
            for i, item in enumerate(node.value):
                stack.append(((*path, i), item, item.start_mark.line + 1))
    return lines


def parse_text(text: str, fmt: str, source: str) -> tuple[Any, dict[Loc, int]]:
    """Parse scenario text as ``"yaml"`` or ``"json"``. Returns the data and a path -> line map."""
    if fmt == "json":
        try:
            return json.loads(text), {}
        except json.JSONDecodeError as e:
            raise ScenarioError(source, [Problem("", f"not valid JSON: {e.msg}", e.lineno)]) from None
    yaml = _yaml()
    if yaml is None:
        raise ScenarioError(source, [Problem("", YAML_HINT)])
    try:
        data = yaml.safe_load(text)
        lines = _yaml_lines(yaml, text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        msg = getattr(e, "problem", None) or str(e)
        raise ScenarioError(source, [Problem("", f"not valid YAML: {msg}", mark.line + 1 if mark else None)]) from None
    return data, lines


def format_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "json"
    if suffix in (".yaml", ".yml"):
        return "yaml"
    raise ScenarioError(str(path), [Problem("", "scenario files must end in .yaml, .yml or .json")])


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _clean(msg: str) -> str:
    for prefix in ("Value error, ", "Assertion failed, "):
        if msg.startswith(prefix):
            msg = msg[len(prefix):]
    return msg


def _pydantic_problems(e: ValidationError, line_of: Callable[[Loc], int | None]) -> list[Problem]:
    out: list[Problem] = []
    seen: set[tuple[Loc, str]] = set()
    for err in e.errors(include_url=False):
        loc = tuple(err["loc"])
        msg = _clean(err["msg"])
        if err["type"] == "missing":
            msg = "this key is required"
        if (loc, msg) in seen:
            continue
        seen.add((loc, msg))
        m = re.match(r"unknown key '([^']+)'", msg)
        line = line_of((*loc, m.group(1))) if m else None
        out.append(Problem(format_loc(loc), msg, line or line_of(loc)))
    return out


def semantic_problems(spec: ScenarioSpec) -> tuple[list[tuple[Loc, str]], dict[Loc, Expr]]:
    """Cross-references pydantic can't see: names, handles, expressions. Returns problems and compiled exprs."""
    problems: list[tuple[Loc, str]] = []
    exprs: dict[Loc, Expr] = {}
    components = list(spec.components)

    for key, comp in spec.components.items():
        if key in RESERVED_NAMES:
            problems.append((("components", key), f"{key!r} is reserved in check expressions; pick another name"))
        elif not _COMPONENT_NAME.match(key):
            problems.append((("components", key), "component names must be lowercase letters, digits and underscores"))
        if "name" in comp.options:
            problems.append((("components", key, "name"), "the key is the component's name; remove 'name'"))

    handles: dict[str, int] = {}
    for i, p in enumerate(spec.people):
        h = (p.handle or _default_handle(p.name)).lower()
        if h == "agent":
            problems.append((("people", i, "handle"), "'agent' is the agent under test; pick another handle"))
        elif h in handles:
            problems.append((("people", i, "handle"), f"two people share the handle {h!r}"))
        handles.setdefault(h, i)

    def check_component(loc: Loc, ref: str | None) -> None:
        if ref is not None and ref not in spec.components:
            problems.append((loc, f"no component named {ref!r} (components: {', '.join(components)})"))

    for i, p in enumerate(spec.people):
        for j, rule in enumerate(p.rules):
            rloc: Loc = ("people", i, "rules", j)
            timed = rule.when.kind == "at"
            if timed and rule.if_ is not None:
                problems.append(((*rloc, "if"), "'if' needs a triggering message; it can't be used with 'at'"))
            if timed and rule.latency is not None:
                problems.append(((*rloc, "latency"), "rules with 'at' run at that exact time; remove 'latency'"))
            for k, act in enumerate(rule.do):
                aloc: Loc = (*rloc, "do", k, act.kind)
                if timed and act.kind == "reply":
                    problems.append((aloc, "there's nothing to reply to at a fixed time; use post, send_dm or "
                                           "send_email"))
                check_component((*aloc, "component"), act.component_ref())
            if rule.if_ is not None:
                try:
                    exprs[(*rloc, "if")] = compile_expr(rule.if_)
                except ExprError as e:
                    problems.append(((*rloc, "if"), str(e)))

    for i, ev in enumerate(spec.events):
        eloc: Loc = ("events", i)
        if ev.as_ == "agent":
            problems.append(((*eloc, "as"), "events can't act as the agent; the agent's actions come from your agent"))
        elif ev.as_ != "system" and ev.as_.lower() not in handles:
            problems.append(((*eloc, "as"), f"nobody has the handle {ev.as_!r} (people: "
                                            f"{', '.join(handles) or 'none'}; or use 'system')"))
        if ev.kind == "reply":
            problems.append(((*eloc, "reply"), "a timed event has nothing to reply to; use post, send_dm or "
                                               "send_email"))
        check_component((*eloc, ev.kind, "component"), ev.component_ref())

    ids: set[str] = set()
    known = [*components, *CHECK_NAMES]
    for i, chk in enumerate(spec.checks):
        cid = chk.id or f"check-{i + 1}"
        if cid in ids:
            problems.append((("checks", i, "id"), f"two checks share the id {cid!r}"))
        ids.add(cid)
        try:
            exprs[("checks", i, "expr")] = compile_expr(chk.expr, known)
        except ExprError as e:
            problems.append((("checks", i, "expr"), str(e)))
    return problems, exprs


def validate_data(data: Any, source: str, lines: dict[Loc, int]) -> tuple[ScenarioSpec, dict[Loc, Expr]]:
    def line_of(loc: Loc) -> int | None:
        loc = tuple(loc)
        while loc:
            if loc in lines:
                return lines[loc]
            loc = loc[:-1]
        return lines.get(())

    if data is None:
        raise ScenarioError(source, [Problem("", "the file is empty")])
    try:
        spec = ScenarioSpec.model_validate(data)
    except ValidationError as e:
        raise ScenarioError(source, _pydantic_problems(e, line_of)) from None
    found, exprs = semantic_problems(spec)
    if found:
        problems = [Problem(format_loc(loc), msg, line_of(loc)) for loc, msg in found]
        raise ScenarioError(source, sorted(problems, key=lambda p: p.line or 0))
    return spec, exprs
