"""run.tools("haystack"): real haystack-ai Tools and an Agent on a scripted chat generator, no network."""

import asyncio
import dataclasses

import pytest

pytest.importorskip("haystack")

from haystack import component  # noqa: E402
from haystack.components.agents import Agent  # noqa: E402
from haystack.dataclasses import ChatMessage, ToolCall  # noqa: E402
from haystack.tools import Tool  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import Payments  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("hs").with_(Payments(charges=CHARGES)).build()


def agent_ops(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


@component
class ScriptedGenerator:
    """A chat generator that replies from a script: tool calls first, then a final answer."""

    def __init__(self):
        self.seen_tools = []
        self.turn = 0

    @component.output_types(replies=list[ChatMessage])
    def run(self, messages: list[ChatMessage], tools=None):
        self.seen_tools.append([t.tool_spec for t in tools or []])
        self.turn += 1
        if self.turn == 1:
            reply = ChatMessage.from_assistant(tool_calls=[
                ToolCall(tool_name="payments_get_charge", arguments={"charge_id": "ch_1"}, id="1")])
        elif self.turn == 2:
            reply = ChatMessage.from_assistant(tool_calls=[
                ToolCall(tool_name="payments_create_refund", arguments={"charge_id": "ch_1", "amount": 25}, id="2"),
                ToolCall(tool_name="payments_get_charge", arguments={"charge_id": "nope"}, id="3")])
        else:
            reply = ChatMessage.from_assistant("Refunded 25.")
        return {"replies": [reply]}

    @component.output_types(replies=list[ChatMessage])
    async def run_async(self, messages: list[ChatMessage], tools=None):
        return self.run(messages, tools)


def test_tools_with_the_exact_schema():
    with env().run() as run:
        raw = {t["name"]: t for t in run.tools("raw")}
        tools = {t.name: t for t in run.tools("haystack")}
        assert all(isinstance(t, Tool) for t in tools.values()) and list(tools) == list(raw)
        spec = tools["payments_create_refund"].tool_spec
        assert spec == {"name": "payments_create_refund", "description": raw["payments_create_refund"]["description"],
                        "parameters": raw["payments_create_refund"]["input_schema"]}
        assert tools["world_time"].parameters["properties"] == {}
        assert "world_wait" not in {t.name for t in run.tools("haystack", include_world_tools=False)}
        opts = run.tools("haystack", outputs_to_state={"last": {}})  # options reach every Tool
        assert all(t.outputs_to_state == {"last": {}} for t in opts)
        if "async_function" in {f.name for f in dataclasses.fields(Tool)}:  # Haystack 3
            assert all(t.async_function is not None for t in tools.values())


def test_invoke_directly():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("haystack")}
        assert '"amount": "900.00"' in tools["payments_get_charge"].invoke(charge_id="ch_1")
        assert "charge_not_found" in tools["payments_get_charge"].invoke(charge_id="nope")  # text, not raised
        refund = tools["payments_create_refund"]
        if hasattr(refund, "invoke_async"):  # Haystack 3
            assert '"status"' in asyncio.run(refund.invoke_async(charge_id="ch_1", amount=5))
        else:  # Haystack 2
            assert '"status"' in refund.invoke(charge_id="ch_1", amount=5)
        assert "error" in tools["payments_create_refund"].invoke(charge_id="ch_1")  # missing amount
        assert [op for op, _ in agent_ops(run)] == ["get_charge", "get_charge", "create_refund", "create_refund"]


def check(run, result, gen):
    ops = agent_ops(run)  # the second turn's two calls may run in parallel, in any order
    assert ops[0] == ("get_charge", {"charge_id": "ch_1"}) and len(ops) == 3
    assert ("create_refund", {"charge_id": "ch_1", "amount": 25}) in ops
    assert ("get_charge", {"charge_id": "nope"}) in ops
    results = [m.tool_call_result for m in result["messages"] if m.tool_call_result]
    assert '"amount": "900.00"' in results[0].result
    assert "charge_not_found" in results[2].result and not results[2].error  # the error reached the model as text
    assert result["last_message"].text == "Refunded 25."
    offered = {s["name"]: s["parameters"] for s in gen.seen_tools[0]}
    assert offered == {t["name"]: t["input_schema"] for t in run.tools("raw")}


def test_agent_run_end_to_end():
    with env().run() as run:
        gen = ScriptedGenerator()
        agent = Agent(chat_generator=gen, tools=run.tools("haystack"))
        agent.warm_up()
        check(run, agent.run(messages=[ChatMessage.from_user("Refund 25 on ch_1")]), gen)


def test_agent_run_async_end_to_end():
    with env().run() as run:
        gen = ScriptedGenerator()
        agent = Agent(chat_generator=gen, tools=run.tools("haystack"))
        check(run, asyncio.run(agent.run_async(messages=[ChatMessage.from_user("Refund 25 on ch_1")])), gen)


def test_tool_invoker():
    try:
        from haystack.components.tools import ToolInvoker
    except ImportError:  # Haystack 3 folded ToolInvoker into Agent
        pytest.skip("this Haystack has no ToolInvoker")
    with env().run() as run:  # runs on Haystack 2
        invoker = ToolInvoker(tools=run.tools("haystack"))
        message = ChatMessage.from_assistant(tool_calls=[
            ToolCall(tool_name="payments_get_charge", arguments={"charge_id": "ch_1"}, id="1"),
            ToolCall(tool_name="payments_get_charge", arguments={"charge_id": "nope"}, id="2")])
        out = invoker.run(messages=[message])["tool_messages"]
        assert '"amount": "900.00"' in out[0].tool_call_result.result
        assert "charge_not_found" in out[1].tool_call_result.result and not out[1].tool_call_result.error
        assert [op for op, _ in agent_ops(run)] == ["get_charge", "get_charge"]
