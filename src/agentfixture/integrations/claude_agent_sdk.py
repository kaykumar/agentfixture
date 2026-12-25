"""``run.tools("claude-agent-sdk")``: the run as an in-process MCP server for the Claude Agent SDK.

    from claude_agent_sdk import ClaudeAgentOptions
    from agentfixture.integrations.claude_agent_sdk import allowed_tools

    options = ClaudeAgentOptions(mcp_servers=run.tools("claude-agent-sdk"), allowed_tools=allowed_tools(run))

Each tool runs in this process against the live run. Tool errors come back to Claude as ``is_error`` results.
"""

from __future__ import annotations

from typing import Any

from ._common import AgentTool, agent_tools

DEFAULT_NAME = "agentfixture"


def _sdk_tool(sdk: Any, t: AgentTool) -> Any:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        res = await t.ainvoke(args)
        return {"content": [{"type": "text", "text": res.content}], "is_error": res.is_error}

    return sdk.SdkMcpTool(name=t.name, description=t.description, input_schema=t.input_schema, handler=handler)


def server(run: Any, *, include_world_tools: bool = True, name: str = DEFAULT_NAME) -> Any:
    """The ``McpSdkServerConfig`` from ``create_sdk_mcp_server``, one SDK tool per run tool."""
    import claude_agent_sdk as sdk

    from .. import __version__

    return sdk.create_sdk_mcp_server(name=name, version=__version__,
                                     tools=[_sdk_tool(sdk, t) for t in agent_tools(run, include_world_tools=include_world_tools)])


def tools(run: Any, *, include_world_tools: bool = True, name: str = DEFAULT_NAME) -> dict[str, Any]:
    """``{name: server}``, ready for ``ClaudeAgentOptions(mcp_servers=...)``."""
    return {name: server(run, include_world_tools=include_world_tools, name=name)}


def allowed_tools(run: Any, *, include_world_tools: bool = True, name: str = DEFAULT_NAME) -> list[str]:
    """The SDK's names for the run's tools (``mcp__agentfixture__<tool>``), for ``allowed_tools``."""
    return [f"mcp__{name}__{t['name']}" for t in run.tools(format="raw", include_world_tools=include_world_tools)]
