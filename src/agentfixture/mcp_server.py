"""Serve a running environment's tools over MCP (stdio), for any MCP-capable agent.

    agentfixture mcp demo
    agentfixture mcp myproject.envs:support_env --report run.jsonl

Works with the ``mcp`` Python SDK 1.x (decorator API) and 2.x (constructor API).
"""

from __future__ import annotations

import inspect
import sys
from typing import Any

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .env import Env, Run
from .integrations._common import run_lock

INSTRUCTIONS = (
    "These tools belong to a simulated environment made with agentfixture. Nothing you do here reaches real "
    "systems. Use world_wait to let simulated time pass while you wait for people to reply."
)


def _tool_list(run: Run) -> list[types.Tool]:
    return [
        types.Tool(name=t["name"], description=t["description"], inputSchema=t["input_schema"])
        for t in run.tools(format="raw")
    ]


def _result(run: Run, name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
    with run_lock(run):  # run.serve_mcp() serves from another thread than the agent's own code
        res = run.handle(name, arguments or {})
    return types.CallToolResult(content=[types.TextContent(type="text", text=res.content)], isError=res.is_error)


def build_server(run: Run) -> Server:
    """An MCP server bound to one live run."""
    name = f"agentfixture-{run.env.name}"
    if "on_list_tools" in inspect.signature(Server.__init__).parameters or _has_overload_param(Server, "on_list_tools"):
        async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(tools=_tool_list(run))

        async def on_call_tool(ctx: Any, params: Any) -> types.CallToolResult:
            return _result(run, params.name, params.arguments)

        return Server(name, version=__version__, instructions=INSTRUCTIONS,
                      on_list_tools=on_list_tools, on_call_tool=on_call_tool)

    server = Server(name, version=__version__, instructions=INSTRUCTIONS)  # mcp 1.x

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return _tool_list(run)

    @server.call_tool()
    async def call_tool(tool_name: str, arguments: dict[str, Any]) -> Any:
        return _result(run, tool_name, arguments)

    return server


def _has_overload_param(cls: type, param: str) -> bool:
    try:
        from typing import get_overloads

        return any(param in inspect.signature(f).parameters for f in get_overloads(cls.__init__))
    except Exception:
        return False


def serve(env: Env, seed: int = 0, report_path: str | None = None) -> None:
    run = env.run(seed=seed)
    run.start()
    server = build_server(run)

    async def main() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    try:
        anyio.run(main)
    except KeyboardInterrupt:
        pass
    finally:
        run.stop()
        if report_path:
            run.save(report_path)
        print(run.report(), file=sys.stderr)
