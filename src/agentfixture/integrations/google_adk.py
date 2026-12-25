"""Google ADK: ``LlmAgent(model=..., tools=run.tools("google-adk"))``.

Each tool is a ``google.adk.tools.BaseTool`` whose function declaration carries the run's JSON schema, built the
way ADK builds MCP tools. ``run_async`` returns ``{"result": text}``, or ``{"error": text}`` for tool errors, so
the agent loop never crashes on a bad call.
"""

from __future__ import annotations

import copy
from typing import Any

from ._common import AgentTool, agent_tools


def _json_schema_declarations() -> bool:
    """Whether this ADK sends raw JSON schemas (``parameters_json_schema``), its default since 1.x."""
    try:
        from google.adk.features import FeatureName, is_feature_enabled
    except ImportError:  # pragma: no cover - older ADK without feature flags
        return False
    return is_feature_enabled(FeatureName.JSON_SCHEMA_FOR_FUNC_DECL)


def _declaration(tool: AgentTool) -> Any:
    from google.genai import types

    schema = copy.deepcopy(tool.input_schema)
    if _json_schema_declarations():
        return types.FunctionDeclaration(name=tool.name, description=tool.description,
                                         parameters_json_schema=schema)
    from google.adk.tools._gemini_schema_util import _to_gemini_schema  # what ADK's own McpTool uses

    return types.FunctionDeclaration(name=tool.name, description=tool.description,
                                     parameters=_to_gemini_schema(schema))


def _tool_class() -> type:
    from google.adk.tools import BaseTool

    class AgentfixtureTool(BaseTool):
        """One of the run's tools, for ADK agents."""

        def __init__(self, tool: AgentTool, **options: Any):
            super().__init__(name=tool.name, description=tool.description, **options)
            self.agent_tool = tool

        def _get_declaration(self) -> Any:
            return _declaration(self.agent_tool)

        async def run_async(self, *, args: dict[str, Any], tool_context: Any) -> Any:
            res = await self.agent_tool.ainvoke(args)
            return {"error": res.content} if res.is_error else {"result": res.content}

    return AgentfixtureTool


def tools(run: Any, *, include_world_tools: bool = True, **tool_options: Any) -> list[Any]:
    """The run's tools as ADK ``BaseTool`` objects. Options (for example ``custom_metadata``) go to each tool."""
    try:
        cls = _tool_class()
    except ImportError as e:
        raise ImportError('run.tools("google-adk") needs Google ADK: pip install "agentfixture[google-adk]"') from e
    return [cls(t, **tool_options) for t in agent_tools(run, include_world_tools=include_world_tools)]
