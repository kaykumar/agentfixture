import json

import pytest

pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")


def _is_error(result):
    # mcp 2.x calls it is_error; 1.x calls it isError
    return getattr(result, "is_error", None) if hasattr(result, "is_error") else result.isError


def test_mcp_server_over_stdio():
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "agentfixture.cli", "mcp", "demo"])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert {"teams_post_message", "payments_create_refund", "world_wait"} <= names
                res = await session.call_tool("payments_get_charge", {"charge_id": "ch_77"})
                assert not _is_error(res) and json.loads(res.content[0].text)["amount"] == "900.00"
                bad = await session.call_tool("payments_get_charge", {"charge_id": "nope"})
                assert _is_error(bad)

    anyio.run(go)
