"""run.tools("llamaindex"): real llama-index-core FunctionTools and a FunctionAgent on its mock LLM, no network."""

import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("llama_index.core")

from llama_index.core.base.llms.types import ChatMessage, MessageRole  # noqa: E402
from llama_index.core.tools import FunctionTool  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import Payments  # noqa: E402
from agentfixture.integrations import tools_for  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("li").with_(Payments(charges=CHARGES)).build()


def agent_ops(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


def test_function_tools_with_the_exact_schema():
    with env().run() as run:
        raw = {t["name"]: t for t in run.tools("raw")}
        tools = {t.metadata.name: t for t in run.tools("llamaindex")}
        assert all(isinstance(t, FunctionTool) for t in tools.values()) and list(tools) == list(raw)
        refund = tools["payments_create_refund"]
        fn = refund.metadata.to_openai_tool()["function"]
        assert fn["description"] == raw["payments_create_refund"]["description"]
        want = raw["payments_create_refund"]["input_schema"]
        assert fn["parameters"] == {k: want[k] for k in ("type", "properties", "required")}
        assert refund.metadata.fn_schema(charge_id="ch_1", amount=5).charge_id == "ch_1"  # still a working model
        assert refund.metadata.fn_schema.__name__ == "PaymentsCreateRefund"
        assert "world_wait" not in {t.metadata.name for t in run.tools("llama-index", include_world_tools=False)}
        assert all(t.metadata.return_direct for t in run.tools("llamaindex", return_direct=True))


def test_calling_tools_directly():
    with env().run() as run:
        tools = {t.metadata.name: t for t in run.tools("llamaindex")}
        out = tools["payments_get_charge"].call(charge_id="ch_1")
        assert '"amount": "900.00"' in out.content and out.tool_name == "payments_get_charge"
        assert "charge_not_found" in asyncio.run(tools["payments_get_charge"].acall(charge_id="nope")).content
        assert '"status": "succeeded"' in tools["payments_create_refund"](charge_id="ch_1", amount=5).content
        assert "error" in tools["payments_create_refund"].call(charge_id="ch_1").content  # missing amount: text
        assert '"now"' in tools["world_time"].call().content
        assert [op for op, _ in agent_ops(run)] == ["get_charge", "get_charge", "create_refund", "create_refund"]


class OddRun:
    """A stand-in run whose tool has argument names that aren't plain Python field names."""

    _started = True
    SCHEMA = {"type": "object", "required": ["json"],
              "properties": {"json": {"type": "string"}, "with-dash": {"type": "string"}, "plain": {"type": "string"}}}

    def __init__(self):
        self.calls = []

    def tools(self, format="raw", include_world_tools=True):
        return [{"name": "echo", "description": "Echo.", "input_schema": self.SCHEMA}]

    def handle(self, name, args):
        self.calls.append(args)
        return SimpleNamespace(content=json.dumps(args), is_error=False)


def test_awkward_argument_names():
    run = OddRun()
    (echo,) = tools_for(run, "llamaindex")
    assert set(echo.metadata.get_parameters_dict()["properties"]) == {"json", "with-dash", "plain"}
    args = {"json": "j", "with-dash": "d", "plain": "p"}
    assert json.loads(echo.call(**args).content) == args  # the names the model sees arrive unchanged
    fields = echo.metadata.fn_schema(**args).model_dump(exclude_none=True)  # Python field names, e.g. field_0
    assert "json" not in fields
    assert json.loads(asyncio.run(echo.acall(**fields)).content) == args  # are mapped back


def test_function_agent_end_to_end():
    from llama_index.core.agent.workflow import FunctionAgent

    try:
        from llama_index.core.base.llms.types import ToolCallBlock
        from llama_index.core.llms import MockFunctionCallingLLM
    except ImportError:  # older llama-index-core has no scriptable function-calling mock
        pytest.skip("this llama-index-core has no MockFunctionCallingLLM with tool-call blocks")

    seen = []

    def respond(messages, **kwargs):
        seen.append([t.metadata.name for t in kwargs.get("tools") or []])
        done = sum(m.role == MessageRole.TOOL for m in messages)
        if done == 0:
            return ChatMessage(role=MessageRole.ASSISTANT, blocks=[
                ToolCallBlock(tool_call_id="1", tool_name="payments_get_charge", tool_kwargs={"charge_id": "ch_1"})])
        if done == 1:
            return ChatMessage(role=MessageRole.ASSISTANT, blocks=[
                ToolCallBlock(tool_call_id="2", tool_name="payments_create_refund",
                              tool_kwargs={"charge_id": "ch_1", "amount": 25}),
                ToolCallBlock(tool_call_id="3", tool_name="payments_get_charge", tool_kwargs={"charge_id": "nope"})])
        return ChatMessage(role=MessageRole.ASSISTANT, content="Refunded 25.")

    with env().run() as run:
        llm = MockFunctionCallingLLM(response_generator=respond)
        agent = FunctionAgent(tools=run.tools("llamaindex"), llm=llm)

        async def go():
            return await agent.run(user_msg="Refund 25 on ch_1")

        result = asyncio.run(go())
        assert "Refunded 25." in str(result)
        assert "payments_create_refund" in seen[0]
        ops = agent_ops(run)  # the second turn's two calls may run in parallel, in any order
        assert ops[0] == ("get_charge", {"charge_id": "ch_1"}) and len(ops) == 3
        assert ("create_refund", {"charge_id": "ch_1", "amount": 25}) in ops
        assert ("get_charge", {"charge_id": "nope"}) in ops
        outputs = {c.tool_name + c.tool_kwargs.get("charge_id", ""): c.tool_output.content
                   for c in result.tool_calls}
        assert "charge_not_found" in outputs["payments_get_chargenope"]  # the error reached the model as text
