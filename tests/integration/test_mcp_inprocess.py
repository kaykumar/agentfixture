"""The MCP server, driven in-process over memory streams so coverage sees it (works with mcp 1.x and 2.x)."""

import json
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")

from mcp import ClientSession  # noqa: E402
from mcp.shared.memory import create_client_server_memory_streams  # noqa: E402

from agentfixture import mcp_server  # noqa: E402
from agentfixture.demo import build_env  # noqa: E402


def _is_error(result):
    return result.is_error if hasattr(result, "is_error") else result.isError


async def _exercise(session):
    await session.initialize()
    tools = await session.list_tools()
    names = {t.name for t in tools.tools}
    ok = await session.call_tool("payments_get_charge", {"charge_id": "ch_77"})
    bad = await session.call_tool("payments_get_charge", {"charge_id": "nope"})
    waited = await session.call_tool("world_wait", {"minutes": 1})
    return names, ok, bad, waited


def test_build_server_lists_and_calls_tools():
    run = build_env().run(seed=1).start()
    server = mcp_server.build_server(run)
    out = {}

    async def go():
        async with create_client_server_memory_streams() as (client, srv):
            async with anyio.create_task_group() as tg:
                tg.start_soon(server.run, srv[0], srv[1], server.create_initialization_options())
                async with ClientSession(*client) as session:
                    out["r"] = await _exercise(session)
                tg.cancel_scope.cancel()

    try:
        anyio.run(go)
    finally:
        run.stop()
    names, ok, bad, waited = out["r"]
    assert {"teams_post_message", "payments_create_refund", "world_wait", "world_time"} <= names
    assert not _is_error(ok) and json.loads(ok.content[0].text)["amount"] == "900.00"
    assert _is_error(bad) and "charge_not_found" in bad.content[0].text
    assert json.loads(waited.content[0].text)["waited_minutes"] == 1
    # every call landed in the run's action log
    assert run.actions.where(actor="agent", op="get_charge").count() == 2


def test_serve_runs_saves_and_reports(monkeypatch, tmp_path, capsys):
    out = {}

    @asynccontextmanager
    async def fake_stdio():
        async with create_client_server_memory_streams() as (client, srv):
            async with anyio.create_task_group() as tg:
                async def drive():
                    async with ClientSession(*client) as session:
                        out["r"] = await _exercise(session)
                    tg.cancel_scope.cancel()

                tg.start_soon(drive)
                yield srv

    monkeypatch.setattr(mcp_server, "stdio_server", fake_stdio)
    report = tmp_path / "run.jsonl"
    mcp_server.serve(build_env(), seed=2, report_path=str(report))
    assert "payments_get_charge" in out["r"][0]
    lines = [json.loads(line) for line in report.read_text().splitlines()]
    assert lines[0]["type"] == "run" and lines[0]["seed"] == 2
    assert any(r["type"] == "action" and r["op"] == "get_charge" for r in lines)
    assert "agentfixture · acme-refunds" in capsys.readouterr().err


def test_serve_stops_cleanly_on_ctrl_c(monkeypatch, capsys):
    from agentfixture.guard import EgressGuard

    def interrupted(fn):
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_server.anyio, "run", interrupted)
    mcp_server.serve(build_env())
    assert EgressGuard._active is None  # the run was stopped, so the guard is gone
    assert "Timeline" in capsys.readouterr().err


def test_overload_probe_never_raises():
    assert mcp_server._has_overload_param(int, "on_list_tools") is False
