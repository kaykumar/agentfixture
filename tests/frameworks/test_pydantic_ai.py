"""Pydantic AI adapter: real Agent runs driven by offline FunctionModel / TestModel (no network)."""

import json

import pytest

pytest.importorskip("pydantic_ai")

from pydantic_ai import Agent, Tool  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402
from pydantic_ai.models.test import TestModel as OfflineTestModel  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import Payments  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("x").with_(Payments(charges=CHARGES)).build()


def test_tools_carry_the_run_schema():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("pydantic-ai")}
        raw = {t["name"]: t for t in run.tools("raw")}
        assert set(tools) == set(raw) and all(isinstance(t, Tool) for t in tools.values())
        get = tools["payments_get_charge"]
        assert get.function_schema.json_schema == raw["payments_get_charge"]["input_schema"]
        assert get.description == raw["payments_get_charge"]["description"]
        assert "world_wait" not in {t.name for t in run.tools("pydantic-ai", include_world_tools=False)}
        assert run.tools("pydantic-ai", sequential=True)[0].sequential is True  # options pass through


def test_agent_run_end_to_end():
    seen = {}

    def model_fn(messages, info: AgentInfo) -> ModelResponse:
        seen["tools"] = {t.name: t.parameters_json_schema for t in info.function_tools}
        returns = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[
                ToolCallPart("payments_get_charge", {"charge_id": "ch_1"}, tool_call_id="c1"),
                ToolCallPart("payments_create_refund", {"charge_id": "nope", "amount": 5}, tool_call_id="c2"),
            ])
        if len(returns) == 2:
            seen["first"] = {p.tool_call_id: p.content for p in returns}
            return ModelResponse(parts=[ToolCallPart("payments_create_refund",
                                                     json.dumps({"charge_id": "ch_1", "amount": 100}),
                                                     tool_call_id="c3")])
        seen["third"] = returns[-1].content
        return ModelResponse(parts=[TextPart("Refunded $100.")])

    with env().run() as run:
        agent = Agent(FunctionModel(model_fn), tools=run.tools("pydantic-ai"))
        result = agent.run_sync("Refund $100 on ch_1")
        assert result.output == "Refunded $100."
        assert seen["tools"]["payments_get_charge"]["required"] == ["charge_id"]  # exact schema reached the model
        assert '"amount": "900.00"' in seen["first"]["c1"]
        assert json.loads(seen["first"]["c2"])["error"] == "charge_not_found"  # error came back as text
        assert json.loads(seen["third"])["status"]
        ops = [(a.op, a.error is None) for a in run.log if a.actor == "agent"]
        assert sorted(ops) == sorted([("get_charge", True), ("create_refund", False), ("create_refund", True)])


def test_test_model_calls_every_tool_without_crashing():
    with env().run() as run:
        agent = Agent(OfflineTestModel(), tools=run.tools("pydantic-ai", include_world_tools=False))
        result = agent.run_sync("go")
        assert result.output  # TestModel calls each tool with made-up arguments, then answers
        assert {a.op for a in run.log if a.actor == "agent"} >= {"get_charge", "list_charges", "create_refund"}


def test_missing_framework_says_how_to_install(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "pydantic_ai", None)
    with env().run() as run, pytest.raises(ImportError, match=r"agentfixture\[pydantic-ai\]"):
        run.tools("pydantic-ai")
