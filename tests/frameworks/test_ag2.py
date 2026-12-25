"""AG2: run.tools("ag2") for AG2 1.x (import ag2) and AG2 Classic (import autogen), each wired to the live run.

The two generations can't be installed together (both are the `ag2` distribution), so each test skips unless
its generation is installed.
"""

import asyncio
import json
from importlib.util import find_spec

import pytest

from agentfixture import Component, Env, tool
from agentfixture.components import Payments
from agentfixture.integrations import ag2 as ag2_adapter
from agentfixture.spec import ToolSpec

AG2 = find_spec("ag2") is not None
CLASSIC = find_spec("autogen") is not None and find_spec("autogen.tools") is not None
needs_ag2 = pytest.mark.skipif(not AG2, reason="needs ag2 >= 1 (pip install ag2)")
needs_classic = pytest.mark.skipif(not CLASSIC, reason="needs AG2 Classic (pip install 'ag2[openai]<1')")

ODD = {"type": "object", "properties": {"with-dash": {"type": "string"}, "json": {"type": "string"},
                                        "n": {"type": "integer", "default": 1}}, "required": ["with-dash"]}


class Odd(Component):
    """A tool whose argument names aren't Python identifiers."""

    kind = "odd"

    def tools(self):
        return [ToolSpec("echo", "Echo the arguments back.", ODD)]

    def call(self, tool, args=None, actor="agent", **kw):
        return super().call(tool, {"payload": dict(args or {})}, actor, **kw)

    @tool
    def echo(self, s, payload: dict) -> dict:
        return payload


def env():
    charges = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]
    return Env.builder("ag2").with_(Payments(charges=charges), Odd("odd")).build()


def agent_calls(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


EXPECTED = [("create_refund", {"charge_id": "ch_1", "amount": 5}), ("get_charge", {"charge_id": "nope"}),
            ("echo", {"payload": {"with-dash": "x"}})]
CALLS = [("c1", "payments_create_refund", {"charge_id": "ch_1", "amount": 5}),
         ("c2", "payments_get_charge", {"charge_id": "nope"}), ("c3", "odd_echo", {"with-dash": "x"})]


def test_neither_generation_installed(monkeypatch):
    monkeypatch.setattr(ag2_adapter, "find_spec", lambda name: None)
    with env().run() as run, pytest.raises(ImportError, match="pip install ag2"):
        run.tools("ag2")


# -- AG2 1.x ----------------------------------------------------------------------
@needs_ag2
def test_ag2_tools_carry_the_run_schema():
    from ag2.tools.final import FunctionTool

    with env().run() as run:
        tools = {t.name: t for t in run.tools("ag2", include_world_tools=False, timeout=30)}
        assert "world_wait" not in tools and all(isinstance(t, FunctionTool) for t in tools.values())
        fn = tools["odd_echo"].schema.function
        assert fn.name == "odd_echo" and fn.description == "Echo the arguments back." and fn.parameters == ODD
        assert tools["odd_echo"].timeout == 30


@needs_ag2
def test_an_ag2_agent_calls_the_run():
    from ag2 import Agent
    from ag2.events import ToolCallEvent, ToolResultEvent
    from ag2.testing import TestConfig

    config = TestConfig([ToolCallEvent(id=c, name=n, arguments=json.dumps(a)) for c, n, a in CALLS], "Refunded 5.",
                        raise_tool_errors=False)

    async def go(run):
        reply = await Agent("support", "You handle refunds.", config=config, tools=run.tools("ag2")).ask("Refund 5.")
        return reply, list(await reply.context.stream.history.get_events())

    with env().run() as run:
        reply, events = asyncio.run(go(run))
        assert reply.body == "Refunded 5."
        assert agent_calls(run) == EXPECTED
        results = {e.name: e.result.parts[0].content for e in events if type(e) is ToolResultEvent}
        assert "charge_not_found" in results["payments_get_charge"]  # tool errors are ordinary results
        assert json.loads(results["odd_echo"]) == {"with-dash": "x"}


@needs_ag2
def test_ag2_timeout_becomes_a_tool_error():
    from ag2.events import ToolCallEvent, ToolErrorEvent

    with env().run() as run:
        slow = run.tools("ag2", timeout=0.01)[0]

        async def never(**kwargs):
            await asyncio.sleep(10)

        slow._call = never
        event = ToolCallEvent(name=slow.name, arguments="{}")
        out = asyncio.run(slow(event, None))
        assert isinstance(out, ToolErrorEvent) and "timed out after 0.01 seconds" in str(out.error)


# -- AG2 Classic ----------------------------------------------------------------
@needs_classic
def test_classic_registers_on_caller_and_executor():
    from autogen import ConversableAgent, LLMConfig

    with env().run() as run:
        assistant = ConversableAgent("assistant", llm_config=LLMConfig({"model": "gpt-4o-mini", "api_key": "sk-x"}))
        user = ConversableAgent("user", llm_config=False, human_input_mode="NEVER")
        tools = run.tools("ag2", caller=assistant, executor=user)
        offered = {t["function"]["name"]: t["function"] for t in assistant.llm_config["tools"]}
        assert offered["odd_echo"]["parameters"] == ODD and len(offered) == len(tools)
        msg = {"role": "assistant", "content": None, "tool_calls": [
            {"id": c, "type": "function", "function": {"name": n, "arguments": json.dumps(a)}} for c, n, a in CALLS]}
        reply = user.generate_reply(messages=[msg], sender=assistant)
        assert agent_calls(run) == EXPECTED
        contents = [r["content"] for r in reply["tool_responses"]]
        assert "charge_not_found" in contents[1] and json.loads(contents[2]) == {"with-dash": "x"}


@needs_classic
def test_classic_tools_without_agents():
    if AG2:  # pragma: no cover - both can't be installed together
        pytest.skip("AG2 1.x is installed, so run.tools('ag2') gives 1.x tools")
    from autogen.tools import Tool

    with env().run() as run:
        tools = run.tools("ag2", include_world_tools=False)
        assert all(isinstance(t, Tool) for t in tools)
        get = {t.name: t for t in tools}["payments_get_charge"]
        assert '"amount": "900.00"' in get(charge_id="ch_1")
