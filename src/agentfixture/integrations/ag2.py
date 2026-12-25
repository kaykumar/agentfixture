"""AG2, both generations, through ``run.tools("ag2")``.

* AG2 1.x (``pip install ag2``, ``import ag2``): ``Agent("support", config=..., tools=run.tools("ag2"))``. Each tool
  is an ``ag2.tools.FunctionTool`` with the tool's own JSON schema.
* AG2 Classic (``pip install "ag2<1"``, ``import autogen``): ``run.tools("ag2", caller=assistant,
  executor=user_proxy)`` registers every tool on the two agents and returns the ``autogen.tools.Tool`` objects.
  Without ``caller``/``executor`` you get the tools to register yourself.

Either way the model's arguments go to the run untouched, and results and tool errors both come back as text.
"""

from __future__ import annotations

from functools import lru_cache
from importlib.util import find_spec
from typing import Any, Callable

from ._common import AgentTool, agent_tools


def _async_function(tool: AgentTool) -> Callable[..., Any]:
    async def call(**kwargs: Any) -> str:
        return await tool.acall(**kwargs)

    call.__name__, call.__doc__ = tool.name, tool.description
    return call


def _function(tool: AgentTool) -> Callable[..., str]:
    def call(**kwargs: Any) -> str:
        return tool(**kwargs)

    call.__name__, call.__doc__ = tool.name, tool.description
    return call


@lru_cache(maxsize=None)
def _tool_class() -> type:
    import asyncio

    from ag2.events import ToolErrorEvent, ToolResultEvent
    from ag2.tools.final import FunctionTool
    from ag2.utils import build_model

    class AgentfixtureTool(FunctionTool):  # type: ignore[misc]
        """One tool of a live agentfixture run. AG2 deep-copies the tools it registers, so the run is reached only
        through a function (functions are never copied)."""

        __slots__ = ("_call",)

        def __init__(self, tool: AgentTool, *, timeout: float | None = None, middleware: Any = ()) -> None:
            call = _async_function(tool)
            super().__init__(build_model(call), name=tool.name, description=tool.description,
                             schema=dict(tool.input_schema), timeout=timeout, middleware=middleware)
            self._call = call

        async def __call__(self, event: Any, context: Any) -> Any:
            # The arguments go to the run as the model sent them; the run validates them and answers with text.
            try:
                result = await asyncio.wait_for(self._call(**event.serialized_arguments), timeout=self.timeout)
            except TimeoutError:
                return ToolErrorEvent.from_call(
                    event, error=TimeoutError(f"Tool {self.name!r} timed out after {self.timeout} seconds"))
            return ToolResultEvent.from_call(event, result=result)

    return AgentfixtureTool


def _classic(run: Any, include_world_tools: bool, caller: Any, executor: Any) -> list[Any]:
    from autogen.tools import Tool

    out = []
    for t in agent_tools(run, include_world_tools=include_world_tools):
        tool = Tool(name=t.name, description=t.description, func_or_tool=_function(t),
                    parameters_json_schema=dict(t.input_schema))
        if caller is not None:
            tool.register_for_llm(caller)
        if executor is not None:
            tool.register_for_execution(executor)
        out.append(tool)
    return out


def tools(run: Any, *, include_world_tools: bool = True, caller: Any = None, executor: Any = None,
          timeout: float | None = None, middleware: Any = ()) -> list[Any]:
    """The run's tools as AG2 tools.

    ``caller``/``executor`` (AG2 Classic) register the tools on those agents. ``timeout`` and ``middleware`` are
    AG2 1.x tool settings.
    """
    if caller is not None or executor is not None or find_spec("ag2") is None:
        if find_spec("autogen") is None:
            raise ImportError("No module named 'ag2' (AG2 1.x) or 'autogen' (AG2 Classic): pip install ag2")
        return _classic(run, include_world_tools, caller, executor)
    cls = _tool_class()
    return [cls(t, timeout=timeout, middleware=middleware)
            for t in agent_tools(run, include_world_tools=include_world_tools)]
