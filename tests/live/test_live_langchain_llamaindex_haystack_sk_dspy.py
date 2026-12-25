"""Live: LangChain, LlamaIndex, Haystack, Semantic Kernel and DSPy, each running Claude."""

from __future__ import annotations

import asyncio

import pytest
from _live import MAX_TURNS, MODEL, finish


def test_langchain(world):
    agents = pytest.importorskip("langchain.agents")
    langchain_anthropic = pytest.importorskip("langchain_anthropic")
    run, task = world
    agent = agents.create_agent(langchain_anthropic.ChatAnthropic(model=MODEL, max_tokens=4000),
                                tools=run.tools("langchain"), system_prompt=task)
    agent.invoke({"messages": [{"role": "user", "content": "Go ahead."}]}, {"recursion_limit": 2 * MAX_TURNS})
    finish(run)


def test_llamaindex(world):
    pytest.importorskip("llama_index.core")
    llm_anthropic = pytest.importorskip("llama_index.llms.anthropic")
    from llama_index.core.agent.workflow import FunctionAgent

    run, task = world
    agent = FunctionAgent(tools=run.tools("llamaindex"), llm=llm_anthropic.Anthropic(model=MODEL, max_tokens=4000),
                          system_prompt=task)

    async def go():
        return await agent.run(user_msg="Go ahead.", max_iterations=MAX_TURNS)

    asyncio.run(go())
    finish(run)


def test_haystack(world):
    pytest.importorskip("haystack")
    generators = pytest.importorskip("haystack_integrations.components.generators.anthropic")
    from haystack.components.agents import Agent
    from haystack.dataclasses import ChatMessage

    run, task = world
    agent = Agent(chat_generator=generators.AnthropicChatGenerator(model=MODEL, generation_kwargs={"max_tokens": 4000}),
                  tools=run.tools("haystack"), system_prompt=task, max_agent_steps=MAX_TURNS)
    if hasattr(agent, "warm_up"):
        agent.warm_up()
    agent.run(messages=[ChatMessage.from_user("Go ahead.")])
    finish(run)


def test_semantic_kernel(world):
    pytest.importorskip("semantic_kernel")
    sk_anthropic = pytest.importorskip("semantic_kernel.connectors.ai.anthropic")
    from semantic_kernel.agents import ChatCompletionAgent

    run, task = world
    service = sk_anthropic.AnthropicChatCompletion(ai_model_id=MODEL)
    agent = ChatCompletionAgent(service=service, name="support", instructions=task, plugins=[run.tools("semantic-kernel")])

    async def go():
        return await agent.get_response(messages="Go ahead.")

    asyncio.run(go())
    finish(run)


def test_dspy(world):
    dspy = pytest.importorskip("dspy")
    run, task = world
    agent = dspy.ReAct("task -> summary", tools=run.tools("dspy"), max_iters=MAX_TURNS)
    with dspy.context(lm=dspy.LM(f"anthropic/{MODEL}", max_tokens=4000, cache=False)):
        agent(task=task)
    finish(run)
