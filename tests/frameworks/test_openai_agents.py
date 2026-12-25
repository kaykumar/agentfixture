"""OpenAI Agents SDK adapter: a real Runner loop driven by an offline fake model (no network, no API key)."""

import asyncio
import json

import pytest

agents = pytest.importorskip("agents")

from agents import Agent, FunctionTool, RunConfig, Runner  # noqa: E402
from agents.items import ModelResponse  # noqa: E402
from agents.models.interface import Model  # noqa: E402
from agents.strict_schema import ensure_strict_json_schema  # noqa: E402
from agents.usage import Usage  # noqa: E402
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import CRM, Payments  # noqa: E402
from agentfixture.integrations.openai_agents import _strict_schema  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("x").with_(Payments(charges=CHARGES), CRM()).build()


def call(name, args, n):
    return ResponseFunctionToolCall(id=f"fc_{n}", call_id=f"call_{n}", type="function_call", name=name,
                                    arguments=args if isinstance(args, str) else json.dumps(args))


def say(text):
    return ResponseOutputMessage(id="msg", type="message", role="assistant", status="completed",
                                 content=[ResponseOutputText(type="output_text", text=text, annotations=[])])


class ScriptedModel(Model):
    """Returns pre-written turns and records what the SDK sent it."""

    def __init__(self, turns):
        self.turns, self.inputs, self.tools = list(turns), [], None

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema, handoffs,
                           tracing, **kwargs):
        self.inputs.append(input)
        self.tools = tools
        return ModelResponse(output=self.turns.pop(0), usage=Usage(), response_id=None)

    def stream_response(self, *args, **kwargs):  # pragma: no cover - not used
        raise NotImplementedError


def outputs(model_input):
    return {i["call_id"]: i["output"] for i in model_input if isinstance(i, dict) and i.get("type")
            == "function_call_output"}


def test_tools_are_function_tools_with_the_run_schema():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("openai-agents")}
        raw = {t["name"]: t for t in run.tools("raw")}
        assert set(tools) == set(raw) and all(isinstance(t, FunctionTool) for t in tools.values())
        get = tools["payments_get_charge"]
        assert get.params_json_schema == raw["payments_get_charge"]["input_schema"]
        assert get.strict_json_schema is False and get.description == raw["payments_get_charge"]["description"]
        assert "world_wait" not in {t.name for t in run.tools("openai-agents", include_world_tools=False)}
        assert run.tools("openai-agents", needs_approval=True)[0].needs_approval is True  # options pass through


def test_agent_run_end_to_end():
    model = ScriptedModel([
        [call("payments_get_charge", {"charge_id": "ch_1"}, 1),
         call("payments_create_refund", {"charge_id": "nope", "amount": 5, "reason": None}, 2)],
        [call("payments_create_refund", {"charge_id": "ch_1", "amount": 100}, 3),
         call("payments_get_charge", "{not json", 4), call("payments_get_charge", "[1]", 5),
         call("world_time", "", 6)],
        [say("Refunded $100.")],
    ])
    with env().run() as run:
        agent = Agent(name="support", instructions="Help.", model=model, tools=run.tools("openai-agents"))
        result = asyncio.run(Runner.run(agent, "Refund $100 on ch_1", run_config=RunConfig(tracing_disabled=True)))
        assert result.final_output == "Refunded $100."
        assert {t.name for t in model.tools} >= {"payments_get_charge", "world_wait"}
        first, second = outputs(model.inputs[1]), outputs(model.inputs[2])
        assert '"amount": "900.00"' in first["call_1"]
        assert json.loads(first["call_2"])["error"] == "charge_not_found"  # tool error reached the model
        assert json.loads(second["call_4"])["error"] == "invalid_arguments"
        assert "JSON object" in json.loads(second["call_5"])["message"]
        assert "now" in json.loads(second["call_6"])
        agent_ops = [(a.op, a.error) for a in run.log if a.actor == "agent"]
        assert ("create_refund", None) in agent_ops and agent_ops[0] == ("get_charge", None)
        assert agent_ops.count(("create_refund", None)) == 1  # the bad refund was logged as an error
        assert [op for op, err in agent_ops if err] == ["create_refund"]


def test_strict_mode_where_it_is_safe():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("openai-agents", strict_json_schema=True)}
        listing = tools["payments_list_charges"]
        assert listing.strict_json_schema is True
        props = listing.params_json_schema["properties"]
        assert set(listing.params_json_schema["required"]) == {"customer_id", "limit"}
        assert {"type": "null"} in props["limit"]["anyOf"] and "Default: 20" in props["limit"]["description"]
        assert tools["crm_create_record"].strict_json_schema is False  # open "values" object: left as is
        assert tools["crm_create_record"].params_json_schema["properties"]["values"]["additionalProperties"] is True
        # the model sends null for "not given": AgentTool drops it and the run applies its default
        res = asyncio.run(listing.on_invoke_tool(None, json.dumps({"customer_id": None, "limit": None})))
        assert json.loads(res)[0]["id"] == "ch_1"


def test_strict_schema_conversion_rules():
    s = ensure_strict_json_schema
    assert _strict_schema({"type": "string"}, s) is None
    closed = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"],
              "additionalProperties": False}
    ok = _strict_schema({"type": "object", "properties": {
        "nested": closed, "tags": {"type": "array", "items": {"type": "string"}},
        "maybe": {"type": ["string", "null"], "description": "d", "default": "a"},
        "note": {"type": "string", "description": "A note.", "default": "hi"},
    }, "required": ["nested"]}, s)
    assert ok["properties"]["maybe"]["type"] == ["string", "null"]
    assert ok["properties"]["maybe"]["description"] == 'd Default: "a".'
    assert ok["properties"]["note"]["description"] == 'A note. Default: "hi".'
    loose_nested = {"type": "object", "properties": {"x": {"type": "string"}}}  # open and optional
    assert _strict_schema({"type": "object", "properties": {"n": loose_nested}}, s) is None
    assert _strict_schema({"type": "object", "properties": {"n": {"anyOf": [{"type": "object"}]}}}, s) is None

    def boom(schema):
        raise ValueError("no")

    assert _strict_schema({"type": "object", "properties": {"a": "not a dict"}}, boom) is None


def test_missing_framework_says_how_to_install(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "agents", None)
    with env().run() as run, pytest.raises(ImportError, match=r"agentfixture\[openai-agents\]"):
        run.tools("openai-agents")
