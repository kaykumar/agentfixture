"""Pydantic AI: ``Agent(model, tools=run.tools("pydantic-ai"))``.

Each tool is a ``pydantic_ai.Tool`` built with ``Tool.from_schema``, so the model sees the run's exact JSON schema.
The run validates the arguments; tool errors reach the model as text.
"""

from __future__ import annotations

import copy
from typing import Any

from ._common import AgentTool, agent_tools


def _function(tool: AgentTool) -> Any:
    async def call(**kwargs: Any) -> str:
        return await tool.acall(**kwargs)

    call.__name__ = tool.name
    call.__doc__ = tool.description
    return call


def tools(run: Any, *, include_world_tools: bool = True, **tool_options: Any) -> list[Any]:
    """The run's tools as ``pydantic_ai.Tool`` objects. Options (for example ``sequential=True``) go to
    ``Tool.from_schema``."""
    try:
        from pydantic_ai import Tool
    except ImportError as e:
        raise ImportError('run.tools("pydantic-ai") needs Pydantic AI: pip install "agentfixture[pydantic-ai]"') from e

    return [Tool.from_schema(_function(t), name=t.name, description=t.description,
                             json_schema=copy.deepcopy(t.input_schema), **tool_options)
            for t in agent_tools(run, include_world_tools=include_world_tools)]
