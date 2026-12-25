"""Live: OpenAI Agents SDK, Pydantic AI, Google ADK and smolagents, each running Claude."""

from __future__ import annotations

import asyncio

import pytest
from _live import MAX_TURNS, MODEL, finish


def test_openai_agents(world):
    agents = pytest.importorskip("agents")
    litellm_model = pytest.importorskip("agents.extensions.models.litellm_model")
    run, task = world
    agent = agents.Agent(name="support", instructions=task, model=litellm_model.LitellmModel(model=f"anthropic/{MODEL}"),
                         tools=run.tools("openai-agents"))
    asyncio.run(agents.Runner.run(agent, "Go ahead.", max_turns=MAX_TURNS,
                                  run_config=agents.RunConfig(tracing_disabled=True)))
    finish(run)


def test_pydantic_ai(world):
    pydantic_ai = pytest.importorskip("pydantic_ai")
    anthropic_models = pytest.importorskip("pydantic_ai.models.anthropic")
    run, task = world
    agent = pydantic_ai.Agent(anthropic_models.AnthropicModel(MODEL), tools=run.tools("pydantic-ai"))
    agent.run_sync(task)
    finish(run)


def test_google_adk(world):
    pytest.importorskip("google.adk")
    lite_llm = pytest.importorskip("google.adk.models.lite_llm")
    from google.adk.agents import LlmAgent
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    run, task = world
    agent = LlmAgent(name="support", model=lite_llm.LiteLlm(model=f"anthropic/{MODEL}"), instruction=task,
                     tools=run.tools("google-adk"))
    runner = InMemoryRunner(agent=agent, app_name="live")

    async def go():
        session = await runner.session_service.create_session(app_name="live", user_id="u")
        message = types.Content(role="user", parts=[types.Part(text="Go ahead.")])
        async for _ in runner.run_async(user_id="u", session_id=session.id, new_message=message):
            pass

    asyncio.run(go())
    finish(run)


def test_smolagents(world):
    smolagents = pytest.importorskip("smolagents")
    pytest.importorskip("litellm")
    run, task = world
    # ToolCallingAgent forces tool use (tool_choice="required"), which Claude Opus 5.5 and later reject;
    # drop_params tells LiteLLM to send "auto" instead.
    model = smolagents.LiteLLMModel(model_id=f"anthropic/{MODEL}", drop_params=True)
    agent = smolagents.ToolCallingAgent(tools=run.tools("smolagents"), model=model, max_steps=MAX_TURNS)
    agent.run(task)
    finish(run)
