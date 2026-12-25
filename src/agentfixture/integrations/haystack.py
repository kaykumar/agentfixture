"""Haystack: ``run.tools("haystack")`` gives ``haystack.tools.Tool`` objects (haystack-ai).

    from haystack.components.agents import Agent

    with env.run() as run:
        agent = Agent(chat_generator=generator, tools=run.tools("haystack"))

Each tool carries the run's exact JSON schema as ``parameters``. On Haystack 3 it also has an async function, so
``Agent.run_async`` doesn't block; on Haystack 2 the tools work with ``ToolInvoker`` and ``Agent`` as well.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from ._common import AgentTool, agent_tools


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """One ``Tool`` per tool in the run. ``options`` go to every ``Tool`` (e.g. ``outputs_to_state``)."""
    from haystack.tools import Tool

    takes_async = "async_function" in {f.name for f in dataclasses.fields(Tool)}  # Haystack 3; 2.x has no such field
    out = []
    for t in agent_tools(run, include_world_tools=include_world_tools):
        fn, afn = _functions(t)
        schema = {"type": "object", "properties": {}, **t.input_schema}
        extra = {"async_function": afn} if takes_async else {}
        out.append(Tool(name=t.name, description=t.description, parameters=schema, function=fn, **extra, **options))
    return out


def _functions(tool: AgentTool) -> tuple[Any, Any]:
    def fn(**kwargs: Any) -> str:
        return tool(**kwargs)

    async def afn(**kwargs: Any) -> str:
        return await tool.acall(**kwargs)

    fn.__name__ = afn.__name__ = tool.name
    fn.__doc__ = afn.__doc__ = tool.description
    return fn, afn
