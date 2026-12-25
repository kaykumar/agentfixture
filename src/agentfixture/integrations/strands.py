"""Strands Agents: ``Agent(tools=run.tools("strands"))``.

Each tool is a ``strands.tools.PythonAgentTool`` with an explicit tool spec (the tool's own JSON schema as
``inputSchema.json``), so no decorator is involved. Tool errors come back to the model as text, with the result's
``status`` set to ``"error"``.
"""

from __future__ import annotations

from typing import Any, Callable

from ._common import AgentTool, agent_tools


def _function(tool: AgentTool) -> Callable[..., dict[str, Any]]:
    def call(tool_use: Any, **_invocation_state: Any) -> dict[str, Any]:
        res = tool.invoke(dict(tool_use.get("input") or {}))
        return {"toolUseId": tool_use.get("toolUseId", ""), "status": "error" if res.is_error else "success",
                "content": [{"text": res.content}]}

    return call


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """The run's tools as Strands tools."""
    if options:
        raise TypeError(f"run.tools('strands') takes no options, got {sorted(options)}")
    from strands.tools import PythonAgentTool

    return [PythonAgentTool(t.name, {"name": t.name, "description": t.description,
                                     "inputSchema": {"json": dict(t.input_schema)}}, _function(t))
            for t in agent_tools(run, include_world_tools=include_world_tools)]
