"""OpenAI Agents SDK: ``Agent(name=..., tools=run.tools("openai-agents"))``.

Each tool is an ``agents.FunctionTool`` with the run's exact JSON schema. Tool errors reach the model as text.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from ._common import AgentTool, agent_tools


def _strict_schema(schema: dict[str, Any], ensure_strict: Any) -> dict[str, Any] | None:
    """A strict-mode version of ``schema`` that accepts the same calls, or ``None`` when there isn't one.

    Strict mode makes every property required and closes every object. Optional top-level properties become
    nullable, so the model can send ``null`` for "not given": ``AgentTool`` drops those and the run applies its
    default. Nested objects that are open or have optional keys can't be expressed exactly, so those tools stay
    non-strict.
    """
    schema = copy.deepcopy(schema)
    if schema.get("type") != "object":
        return None
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])

    def loose(node: Any) -> bool:
        """A nested object strict mode would change: open to extra keys, or with optional keys."""
        if isinstance(node, list):
            return any(loose(v) for v in node)
        if not isinstance(node, dict):
            return False
        if node.get("type") == "object" or isinstance(node.get("properties"), dict):
            keys = set(node.get("properties") or {})
            if node.get("additionalProperties") is not False or keys - set(node.get("required") or []):
                return True
        return any(loose(v) for v in node.values())

    if any(loose(sub) for sub in props.values()):
        return None
    for name, sub in list(props.items()):
        if name in required or not isinstance(sub, dict):
            continue
        sub = dict(sub)
        default = sub.pop("default", None)
        if default is not None:
            note = f"Default: {json.dumps(default)}."
            sub["description"] = f"{sub['description']} {note}" if sub.get("description") else note
        desc = sub.pop("description", None)
        types = sub.get("type")
        types = [types] if isinstance(types, str) else list(types or [])
        nullable = "null" in types or any(isinstance(o, dict) and o.get("type") == "null"
                                          for o in sub.get("anyOf") or [])
        props[name] = sub if nullable else {"anyOf": [sub, {"type": "null"}]}
        if desc:
            props[name]["description"] = desc
    schema["properties"] = props
    try:
        return ensure_strict(schema)
    except Exception:  # agents.exceptions.UserError: something strict mode can't express
        return None


def _invoker(tool: AgentTool) -> Any:
    async def on_invoke_tool(ctx: Any, args_json: str) -> str:
        try:
            args = json.loads(args_json) if args_json and args_json.strip() else {}
        except json.JSONDecodeError as e:
            return json.dumps({"error": "invalid_arguments", "message": f"Arguments are not valid JSON: {e}"})
        if not isinstance(args, dict):
            return json.dumps({"error": "invalid_arguments", "message": "Arguments must be a JSON object."})
        return (await tool.ainvoke(args)).content

    return on_invoke_tool


def tools(run: Any, *, include_world_tools: bool = True, strict_json_schema: bool = False,
          **tool_options: Any) -> list[Any]:
    """The run's tools as ``agents.FunctionTool`` objects.

    ``strict_json_schema=True`` turns on OpenAI strict mode for each tool whose schema converts without changing
    what it accepts (optional fields become nullable); the rest stay non-strict. Other options (for example
    ``needs_approval`` or ``timeout_seconds``) are passed to every ``FunctionTool``.
    """
    try:
        from agents import FunctionTool
        from agents.strict_schema import ensure_strict_json_schema
    except ImportError as e:
        raise ImportError('run.tools("openai-agents") needs the OpenAI Agents SDK: '
                          'pip install "agentfixture[openai-agents]"') from e

    out = []
    for t in agent_tools(run, include_world_tools=include_world_tools):
        schema = _strict_schema(t.input_schema, ensure_strict_json_schema) if strict_json_schema else None
        out.append(FunctionTool(
            name=t.name, description=t.description,
            params_json_schema=schema if schema is not None else copy.deepcopy(t.input_schema),
            on_invoke_tool=_invoker(t), strict_json_schema=schema is not None, **tool_options))
    return out
