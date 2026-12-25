"""run.tools("claude-agent-sdk"): an in-process SDK MCP server, driven offline through the server the SDK built."""

import json

import pytest

sdk = pytest.importorskip("claude_agent_sdk")
anyio = pytest.importorskip("anyio")

from mcp import ClientSession  # noqa: E402
from mcp.shared.memory import create_client_server_memory_streams  # noqa: E402

from agentfixture.demo import build_env  # noqa: E402
from agentfixture.integrations import claude_agent_sdk as adapter  # noqa: E402


def _is_error(result):
    return result.is_error if hasattr(result, "is_error") else result.isError


def _drive(server, calls):
    """List the tools and make ``calls`` through the SDK's own mcp Server, the way Claude Code reaches it."""
    out = {}

    async def go():
        async with create_client_server_memory_streams() as (client, srv):
            async with anyio.create_task_group() as tg:
                tg.start_soon(server.run, srv[0], srv[1], server.create_initialization_options())
                async with ClientSession(*client) as session:
                    await session.initialize()
                    out["tools"] = (await session.list_tools()).tools
                    out["results"] = [await session.call_tool(name, args) for name, args in calls]
                tg.cancel_scope.cancel()

    anyio.run(go)
    return out["tools"], out["results"]


def test_one_line_options_and_tool_calls_land_in_the_run():
    with build_env().run(seed=1) as run:
        servers = run.tools("claude-agent-sdk")
        options = sdk.ClaudeAgentOptions(mcp_servers=servers, allowed_tools=adapter.allowed_tools(run))
        assert list(options.mcp_servers) == ["agentfixture"]
        config = servers["agentfixture"]
        assert config["type"] == "sdk" and config["name"] == "agentfixture"
        assert "mcp__agentfixture__payments_create_refund" in options.allowed_tools
        assert "mcp__agentfixture__world_wait" in options.allowed_tools

        tools, (ok, bad, waited, invalid) = _drive(config["instance"], [
            ("payments_get_charge", {"charge_id": "ch_77"}),
            ("payments_get_charge", {"charge_id": "nope"}),
            ("world_wait", {"minutes": 1}),
            ("payments_get_charge", {}),
        ])
        by_name = {t.name: t for t in tools}
        raw = {t["name"]: t for t in run.tools(format="raw")}
        assert set(by_name) == set(raw)
        schema = getattr(by_name["payments_get_charge"], "input_schema", None) or by_name["payments_get_charge"].inputSchema
        assert schema == raw["payments_get_charge"]["input_schema"]
        assert by_name["payments_get_charge"].description == raw["payments_get_charge"]["description"]
        assert not _is_error(ok) and json.loads(ok.content[0].text)["amount"] == "900.00"
        assert _is_error(bad) and json.loads(bad.content[0].text)["error"] == "charge_not_found"
        assert json.loads(waited.content[0].text)["waited_minutes"] == 1
        assert _is_error(invalid)  # the SDK checks arguments against the schema before the run sees them
        assert run.actions.where(actor="agent", op="get_charge").count() == 2


def test_options_name_and_world_tools():
    with build_env().run(seed=1) as run:
        servers = run.tools("claude_agent_sdk", include_world_tools=False, name="world")
        assert list(servers) == ["world"] and servers["world"]["name"] == "world"
        tools, _ = _drive(servers["world"]["instance"], [])
        assert "world_wait" not in {t.name for t in tools}
        names = adapter.allowed_tools(run, include_world_tools=False, name="world")
        assert names and all(n.startswith("mcp__world__") for n in names)
        assert "mcp__world__world_wait" not in names
        assert adapter.server(run)["name"] == "agentfixture"
