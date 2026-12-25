"""smolagents: ``CodeAgent(tools=run.tools("smolagents"), model=...)``.

Each tool is a generated ``smolagents.Tool`` subclass. ``inputs`` come from the run's JSON schema and ``forward``
gets a real signature (required arguments first, optional ones default to ``None``), so smolagents' own checks
pass and code agents can call tools by keyword or by position. Tool errors come back as text.
"""

from __future__ import annotations

import inspect
import json
import keyword
import re
from typing import Any, Optional

from ._common import AgentTool, agent_tools

_TYPES = {"string", "boolean", "integer", "number", "array", "object", "null"}


def _identifier(name: str, taken: set[str] | None = None) -> str:
    safe = re.sub(r"\W", "_", name) or "_"
    if safe[0].isdigit():
        safe = f"_{safe}"
    if keyword.iskeyword(safe):
        safe += "_"
    while taken is not None and safe in taken:
        safe += "_"
    return safe


def _input(schema: Any) -> tuple[Any, bool]:
    """smolagents' ``type`` for one property (a name, a list of names, or ``"any"``) and whether it allows null."""
    if not isinstance(schema, dict):
        return "any", False
    kinds: list[str] = []
    raw = schema.get("type")
    if isinstance(raw, str):
        kinds = [raw]
    elif isinstance(raw, list):
        kinds = [k for k in raw if isinstance(k, str)]
    else:
        for key in ("anyOf", "oneOf"):
            for option in schema.get(key) or []:
                sub, nullable = _input(option)
                if sub == "any":
                    return "any", any(_input(o)[1] for o in schema[key])
                kinds += ([sub] if isinstance(sub, str) else sub) + (["null"] if nullable else [])
    if not kinds or any(k not in _TYPES for k in kinds):
        return "any", "null" in kinds
    nullable = "null" in kinds
    kinds = list(dict.fromkeys(k for k in kinds if k != "null"))
    if not kinds:
        return "null", True
    if len(kinds) > 1 and "number" in kinds and "integer" not in kinds:
        kinds.append("integer")  # smolagents only lets an int stand in for "number" when it's the sole type
    return (kinds[0] if len(kinds) == 1 else kinds), nullable


def _tool_class(tool: AgentTool) -> type:
    from smolagents import Tool

    props = tool.input_schema.get("properties") or {}
    required = set(tool.input_schema.get("required") or [])
    inputs: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}  # python parameter name -> schema property name
    params_required, params_optional = [], []
    annotations: dict[str, Any] = {}
    for prop, sub in props.items():
        safe = _identifier(prop, set(names) | {"self"})
        names[safe] = prop
        kind, nullable = _input(sub)
        desc = (sub.get("description") if isinstance(sub, dict) else None) or prop.replace("_", " ")
        if safe != prop:
            desc = f"{desc} (the {prop!r} field)"
        if isinstance(sub, dict) and sub.get("enum"):
            desc = f"{desc} One of: {', '.join(map(str, sub['enum']))}."
        entry: dict[str, Any] = {"type": kind, "description": desc}
        if prop in required:
            if nullable:
                entry["nullable"] = True
            annotations[safe] = Optional[Any] if nullable else Any
            params_required.append(inspect.Parameter(safe, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                     annotation=annotations[safe]))
        else:
            entry["nullable"] = True  # smolagents marks every argument with a default as nullable
            annotations[safe] = Optional[Any]
            params_optional.append(inspect.Parameter(safe, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                     default=None, annotation=annotations[safe]))
        inputs[safe] = entry
    signature = inspect.Signature([inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
                                   *params_required, *params_optional], return_annotation=str)

    def forward(self: Any, *args: Any, **kwargs: Any) -> str:
        try:
            bound = signature.bind(self, *args, **kwargs)
        except TypeError as e:
            return json.dumps({"error": "invalid_arguments", "message": f"{tool.name}: {e}"})
        given = {names[k]: v for k, v in bound.arguments.items() if k != "self"}
        return tool.invoke(given).content

    forward.__signature__ = signature  # type: ignore[attr-defined]
    forward.__annotations__ = {**annotations, "return": str}
    attrs = {"name": _identifier(tool.name), "description": tool.description, "inputs": inputs,
             "output_type": "string", "forward": forward, "agent_tool": tool, "__doc__": tool.description,
             "__module__": __name__}
    return type(f"{_identifier(tool.name).title().replace('_', '')}Tool", (Tool,), attrs)


def tools(run: Any, *, include_world_tools: bool = True) -> list[Any]:
    """The run's tools as ``smolagents.Tool`` instances, one generated subclass per tool."""
    try:
        import smolagents  # noqa: F401
    except ImportError as e:
        raise ImportError('run.tools("smolagents") needs smolagents: pip install "agentfixture[smolagents]"') from e
    return [_tool_class(t)() for t in agent_tools(run, include_world_tools=include_world_tools)]
