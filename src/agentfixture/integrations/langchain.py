"""LangChain and LangGraph: ``run.tools("langchain")`` gives ``StructuredTool`` objects (langchain-core).

    from langchain.agents import create_agent

    with env.run() as run:
        agent = create_agent(model, run.tools("langchain"))

The tools carry the run's exact JSON schema (a dict ``args_schema``), so the model sees the same argument names the
run validates, and arguments reach the run unchanged. They work in LangGraph's ``ToolNode`` and
``create_react_agent`` too, sync or async.
"""

from __future__ import annotations

import functools
import json
from typing import Any

from ._common import AgentTool, agent_tools

# StructuredTool.run() passes these to ``_run`` itself, so a tool argument with one of these names would clash.
_RESERVED = ("config", "run_manager", "callbacks")
_PREFIX = "__agentfixture_arg_"


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """One ``StructuredTool`` per tool in the run. ``options`` go to every ``StructuredTool`` (e.g. ``tags``)."""
    cls = _tool_class()
    return [_structured_tool(cls, t, options) for t in agent_tools(run, include_world_tools=include_world_tools)]


def _structured_tool(cls: Any, tool: AgentTool, options: dict[str, Any]) -> Any:
    def func(**kwargs: Any) -> str:
        return tool(**_unwrap(kwargs))

    async def coroutine(**kwargs: Any) -> str:
        return await tool.acall(**_unwrap(kwargs))

    func.__name__ = coroutine.__name__ = tool.name
    schema = {"type": "object", "properties": {}, **tool.input_schema}  # tool.args needs "properties"
    return cls(name=tool.name, description=tool.description, args_schema=schema, func=func, coroutine=coroutine,
               **options)


def _unwrap(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {k.removeprefix(_PREFIX): v for k, v in kwargs.items()}


def _from_text(text: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Turn a string input into arguments: a JSON object as is; anything else fills a tool's only argument."""
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if isinstance(value, dict):
        return value
    props = list(schema.get("properties") or {})
    return {props[0] if len(props) == 1 else "input": text}  # with several arguments, the run explains what's wrong


@functools.cache
def _tool_class() -> type:
    from langchain_core.tools import StructuredTool

    class RunTool(StructuredTool):
        """A ``StructuredTool`` that also takes a JSON string as input (older agents and ``tool.invoke("{...}")``),
        and lets the run's tools have arguments named like ``StructuredTool``'s own keywords."""

        def _parse_input(self, tool_input: str | dict[str, Any], tool_call_id: str | None) -> Any:
            if isinstance(tool_input, str):
                tool_input = _from_text(tool_input, self.args_schema)  # type: ignore[arg-type]
            parsed = super()._parse_input(tool_input, tool_call_id)
            return {(_PREFIX + k if k in _RESERVED else k): v for k, v in parsed.items()}  # type: ignore[union-attr]

    return RunTool
