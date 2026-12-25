"""AutoGen (autogen-agentchat): run.tools("autogen") gives autogen_core BaseTools wired to the live run."""

import asyncio
import json

import pytest

pytest.importorskip("autogen_core")
pytest.importorskip("autogen_agentchat")

from autogen_agentchat.agents import AssistantAgent  # noqa: E402
from autogen_core import CancellationToken, FunctionCall  # noqa: E402
from autogen_core.models import CreateResult, ModelInfo, RequestUsage  # noqa: E402
from autogen_core.tools import BaseTool  # noqa: E402

from agentfixture import Component, Env, tool  # noqa: E402
from agentfixture.components import Payments  # noqa: E402
from agentfixture.spec import ToolSpec  # noqa: E402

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
    return Env.builder("autogen").with_(Payments(charges=charges), Odd("odd")).build()


def agent_calls(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


def test_tools_are_autogen_tools_with_the_run_schema():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("autogen", include_world_tools=False)}
        assert "world_wait" not in tools and all(isinstance(t, BaseTool) for t in tools.values())
        schema = tools["odd_echo"].schema
        assert schema["name"] == "odd_echo" and schema["description"] == "Echo the arguments back."
        assert schema["parameters"] == {**ODD, "required": ["with-dash"]} and schema["strict"] is False
        token = CancellationToken()
        get = tools["payments_get_charge"]
        assert '"amount": "900.00"' in asyncio.run(get.run_json({"charge_id": "ch_1"}, token))
        assert "charge_not_found" in asyncio.run(get.run_json({"charge_id": "nope"}, token))  # text, not raised
        assert "invalid_arguments" in asyncio.run(get.run_json({}, token))
        odd = tools["odd_echo"]
        assert json.loads(asyncio.run(odd.run_json({"with-dash": "a", "json": "b"}, token))) == {"with-dash": "a",
                                                                                                "json": "b"}
        args = odd.args_type().model_validate({"with-dash": "a"})  # the typed path keeps the original names
        assert json.loads(asyncio.run(odd.run(args, token))) == {"with-dash": "a", "n": 1}
        assert odd.return_value_as_string("x") == "x"


def test_options_are_rejected():
    with env().run() as run, pytest.raises(TypeError, match="takes no options"):
        run.tools("autogen", strict=True)


def test_an_assistant_agent_calls_the_run():
    ReplayChatCompletionClient = pytest.importorskip("autogen_ext.models.replay").ReplayChatCompletionClient

    usage = RequestUsage(prompt_tokens=0, completion_tokens=0)
    calls = [FunctionCall(id="1", name="payments_create_refund", arguments=json.dumps({"charge_id": "ch_1", "amount": 5})),
             FunctionCall(id="2", name="payments_get_charge", arguments=json.dumps({"charge_id": "nope"})),
             FunctionCall(id="3", name="odd_echo", arguments=json.dumps({"with-dash": "x"}))]
    client = ReplayChatCompletionClient(
        [CreateResult(finish_reason="function_calls", content=calls, usage=usage, cached=False), "Refunded 5."],
        model_info=ModelInfo(vision=False, function_calling=True, json_output=False, family="unknown",
                             structured_output=False),
    )

    async def go(run):
        agent = AssistantAgent("support", model_client=client, tools=run.tools("autogen"), reflect_on_tool_use=True)
        return await agent.run(task="Refund 5 on ch_1.")

    with env().run() as run:
        result = asyncio.run(go(run))
        assert result.messages[-1].content == "Refunded 5."
        # one turn's tool calls may run concurrently, so compare without order
        assert sorted(agent_calls(run), key=repr) == sorted([("create_refund", {"charge_id": "ch_1", "amount": 5}),
                                                             ("get_charge", {"charge_id": "nope"}),
                                                             ("echo", {"payload": {"with-dash": "x"}})], key=repr)
        executed = [m for m in result.messages if type(m).__name__ == "ToolCallExecutionEvent"][0].content
        assert [r.is_error for r in executed] == [False, False, False]
        assert "charge_not_found" in executed[1].content and '"with-dash": "x"' in executed[2].content
        offered = {t.name if hasattr(t, "name") else t["name"] for t in client.create_calls[0]["tools"]}
        assert {"payments_create_refund", "odd_echo", "world_wait"} <= offered
