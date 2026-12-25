"""Live: the Claude Messages API (a hand-written loop and the SDK's tool runner) and the Claude Agent SDK."""

from __future__ import annotations

import asyncio
import shutil

import pytest
from _live import MAX_TURNS, MODEL, finish


def _anthropic():
    """The anthropic SDK, if it's new enough (2.25+: output_config, fallbacks, the tool runner's ToolError)."""
    anthropic = pytest.importorskip("anthropic")
    major, minor = (int(p) for p in anthropic.__version__.split(".")[:2])
    if (major, minor) < (2, 25):
        pytest.skip(f"needs anthropic 2.25 or later, found {anthropic.__version__}")
    return anthropic


def test_messages_api_loop(world):
    anthropic = _anthropic()
    run, task = world
    client = anthropic.Anthropic()
    tools = run.tools("anthropic")
    messages: list[dict] = [{"role": "user", "content": task}]
    for _ in range(MAX_TURNS):
        response = client.beta.messages.create(
            model=MODEL, max_tokens=4000, tools=tools, messages=messages, output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        )
        assert response.stop_reason != "refusal", getattr(response, "stop_details", None)
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            break
        results = []
        for block in response.content:
            if block.type == "tool_use":
                r = run.handle(block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": r.content, "is_error": r.is_error})
        messages.append({"role": "user", "content": results})
    finish(run)


def test_tool_runner(world):
    anthropic = _anthropic()
    run, task = world
    runner = anthropic.Anthropic().beta.messages.tool_runner(
        model=MODEL, max_tokens=4000, tools=run.tools("anthropic-tool-runner"),
        messages=[{"role": "user", "content": task}], max_iterations=MAX_TURNS,
    )
    runner.until_done()
    finish(run)


def test_claude_agent_sdk(world):
    sdk = pytest.importorskip("claude_agent_sdk")
    from agentfixture.integrations.claude_agent_sdk import allowed_tools

    run, task = world
    options = sdk.ClaudeAgentOptions(
        model=MODEL, mcp_servers=run.tools("claude-agent-sdk"), allowed_tools=allowed_tools(run),
        tools=[], max_turns=MAX_TURNS, setting_sources=[],
    )

    async def go():
        async for _ in sdk.query(prompt=task, options=options):
            pass

    try:
        asyncio.run(go())
    except sdk.CLINotFoundError:  # pragma: no cover - depends on the machine
        if shutil.which("claude") is None:
            pytest.skip("the Claude Agent SDK needs the Claude Code CLI")
        raise
    finish(run)
