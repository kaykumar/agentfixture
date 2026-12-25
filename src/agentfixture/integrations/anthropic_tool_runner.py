"""``run.tools("anthropic-tool-runner")``: the run's tools for the ``anthropic`` SDK's beta tool runner.

    runner = client.beta.messages.tool_runner(model=..., max_tokens=1024, messages=[...],
                                              tools=run.tools("anthropic-tool-runner"))

Pass ``asynchronous=True`` for ``AsyncAnthropic``'s runner. Tool errors come back to Claude with ``is_error``.
"""

from __future__ import annotations

from typing import Any

from ._common import AgentTool, agent_tools


def _spec(tool: AgentTool) -> dict[str, Any]:
    return {"name": tool.name, "description": tool.description, "input_schema": tool.input_schema}


def tools(run: Any, *, include_world_tools: bool = True, asynchronous: bool = False) -> list[Any]:
    """One runnable tool per run tool: ``BetaBuiltinFunctionTool`` (or the async one) from ``anthropic.lib.tools``."""
    from anthropic.lib.tools import BetaAsyncBuiltinFunctionTool, BetaBuiltinFunctionTool, ToolError

    class RunTool(BetaBuiltinFunctionTool):
        def __init__(self, tool: AgentTool):
            self.tool = tool

        def to_dict(self) -> Any:
            return _spec(self.tool)

        def call(self, input: object) -> Any:
            res = self.tool.invoke(input if isinstance(input, dict) else {})
            if res.is_error:
                raise ToolError(res.content)
            return res.content

    class AsyncRunTool(BetaAsyncBuiltinFunctionTool):
        def __init__(self, tool: AgentTool):
            self.tool = tool

        def to_dict(self) -> Any:
            return _spec(self.tool)

        async def call(self, input: object) -> Any:
            res = await self.tool.ainvoke(input if isinstance(input, dict) else {})
            if res.is_error:
                raise ToolError(res.content)
            return res.content

    cls = AsyncRunTool if asynchronous else RunTool
    return [cls(t) for t in agent_tools(run, include_world_tools=include_world_tools)]
