"""Live: CrewAI, AutoGen, AG2, Agno and Strands Agents, each running Claude."""

from __future__ import annotations

import asyncio

import pytest
from _live import MAX_TURNS, MODEL, finish


def test_crewai(world):
    crewai = pytest.importorskip("crewai")
    run, task = world
    agent = crewai.Agent(role="Support agent", goal="Handle the support inbox", backstory="You work at Acme.",
                         llm=crewai.LLM(model=f"anthropic/{MODEL}", max_tokens=4000), tools=run.tools("crewai"),
                         max_iter=MAX_TURNS, verbose=False)
    job = crewai.Task(description=task, expected_output="A one-line summary of what you did.", agent=agent)
    crewai.Crew(agents=[agent], tasks=[job], verbose=False).kickoff()
    finish(run)


def test_autogen(world):
    agents = pytest.importorskip("autogen_agentchat.agents")
    anthropic_client = pytest.importorskip("autogen_ext.models.anthropic")
    run, task = world
    from autogen_core.models import ModelInfo

    # AutoGen's table of Claude models lags behind; without model_info it assumes a newer model can't call tools.
    info = ModelInfo(vision=True, function_calling=True, json_output=True, structured_output=True, family="unknown")
    client = anthropic_client.AnthropicChatCompletionClient(model=MODEL, max_tokens=4000, model_info=info)
    agent = agents.AssistantAgent("support", model_client=client, tools=run.tools("autogen"), system_message=task,
                                  max_tool_iterations=MAX_TURNS)

    async def go():
        try:
            await agent.run(task="Go ahead.")
        finally:
            await client.close()

    try:
        asyncio.run(go())
    except TypeError as e:  # autogen-ext 0.7 always sends temperature; anthropic 2.x and Claude Opus 5.5+ reject it
        if "temperature" not in str(e):
            raise
        pytest.xfail(f"AutoGen's Anthropic client sends temperature, which current Claude models reject: {e}")
    finish(run)


def test_ag2(world):
    ag2 = pytest.importorskip("ag2")
    config = pytest.importorskip("ag2.config")
    run, task = world

    async def go():
        agent = ag2.Agent("support", task, config=config.AnthropicConfig(model=MODEL, max_tokens=4000), tools=run.tools("ag2"))
        await agent.ask("Go ahead.")

    asyncio.run(go())
    finish(run)


def test_agno(world):
    agno_agent = pytest.importorskip("agno.agent")
    agno_anthropic = pytest.importorskip("agno.models.anthropic")
    run, task = world
    agent = agno_agent.Agent(model=agno_anthropic.Claude(id=MODEL, max_tokens=4000), tools=run.tools("agno"),
                             instructions=task, telemetry=False)
    agent.run("Go ahead.")
    finish(run)


def test_strands(world):
    strands = pytest.importorskip("strands")
    strands_anthropic = pytest.importorskip("strands.models.anthropic")
    run, task = world
    model = strands_anthropic.AnthropicModel(model_id=MODEL, max_tokens=4000)
    agent = strands.Agent(model=model, tools=run.tools("strands"), system_prompt=task, callback_handler=None)
    agent("Go ahead.")
    finish(run)
