"""CrewAI: ``Agent(role=..., tools=run.tools("crewai"))``.

Each tool is a ``crewai.tools.BaseTool`` whose ``args_schema`` is built from the tool's JSON schema. CrewAI never
caches their results (the world changes between calls), and tool errors come back to the agent as text.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from ._common import agent_tools


def _no_cache(_args: Any = None, _result: Any = None) -> bool:
    return False  # pragma: no cover - only used when CrewAI drops its own never-cache function


@lru_cache(maxsize=None)
def _tool_class() -> type:
    from crewai.tools import BaseTool
    from pydantic import PrivateAttr

    class AgentfixtureTool(BaseTool):  # type: ignore[misc, valid-type]
        """One tool of a live agentfixture run."""

        _tool: Any = PrivateAttr(default=None)

        def _args(self, kwargs: dict[str, Any]) -> dict[str, Any]:
            # CrewAI validates against args_schema and passes field names on; properties whose names aren't valid
            # Python identifiers ("with-dash", "json") need their original names back.
            try:
                return self.args_schema.model_validate(kwargs).model_dump(by_alias=True)
            except Exception:
                return kwargs  # the run reports what's wrong, as text

        def _run(self, **kwargs: Any) -> str:
            return self._tool(**self._args(kwargs))

        async def _arun(self, **kwargs: Any) -> str:
            return await self._tool.acall(**self._args(kwargs))

    return AgentfixtureTool


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """The run's tools as CrewAI tools. ``options`` go to each tool, e.g. ``max_usage_count=5``."""
    from crewai.tools import base_tool

    # CrewAI caches results by tool name and arguments; a stateful world must never be answered from that cache.
    never = getattr(base_tool, "_never_cache_function", _no_cache)
    cls = _tool_class()
    out = []
    for t in agent_tools(run, include_world_tools=include_world_tools):
        tool = cls(name=t.name, description=t.description, args_schema=t.model(), cache_function=never, **options)
        tool._tool = t
        out.append(tool)
    return out
