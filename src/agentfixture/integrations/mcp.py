"""``run.tools("mcp")``: the live run over MCP (streamable HTTP), for any MCP-capable framework or client.

    server = run.tools("mcp")      # {"type": "http", "url": "http://127.0.0.1:<port>/mcp"}

Starts ``run.serve_mcp()`` if it isn't serving yet. The server stops with the run.
"""

from __future__ import annotations

from typing import Any


def tools(run: Any, *, include_world_tools: bool = True, host: str = "127.0.0.1", port: int = 0) -> dict[str, str]:
    """The MCP server config (``type`` and ``url``) that Claude Code, the Agent SDKs and MCP clients take."""
    if not include_world_tools:
        raise ValueError("run.tools('mcp') serves every tool, world tools included; "
                         "build the env without the tools you want to hide instead")
    return {"type": "http", "url": run.serve_mcp(host=host, port=port)}
