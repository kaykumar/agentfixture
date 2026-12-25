"""Google ADK adapter: declarations, direct calls, and an LlmAgent run with an offline fake LLM (no Gemini)."""

import asyncio
import json

import pytest

pytest.importorskip("google.adk")

from google.adk.agents import LlmAgent  # noqa: E402
from google.adk.features import FeatureName  # noqa: E402
from google.adk.features._feature_registry import temporary_feature_override  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.adk.tools import BaseTool  # noqa: E402
from google.genai import types  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import Payments  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("x").with_(Payments(charges=CHARGES)).build()


def test_declarations_carry_the_run_schema():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("google-adk")}
        raw = {t["name"]: t for t in run.tools("raw")}
        assert set(tools) == set(raw) and all(isinstance(t, BaseTool) for t in tools.values())
        decl = tools["payments_get_charge"]._get_declaration()
        assert isinstance(decl, types.FunctionDeclaration) and decl.name == "payments_get_charge"
        assert decl.parameters_json_schema == raw["payments_get_charge"]["input_schema"]
        assert decl.description == raw["payments_get_charge"]["description"]
        assert "world_wait" not in {t.name for t in run.tools("google-adk", include_world_tools=False)}
        assert run.tools("google-adk", custom_metadata={"k": 1})[0].custom_metadata == {"k": 1}


def test_declarations_without_json_schema_feature_use_genai_schema():
    with env().run() as run, temporary_feature_override(FeatureName.JSON_SCHEMA_FOR_FUNC_DECL, False):
        tools = {t.name: t for t in run.tools("google-adk")}
        decl = tools["payments_create_refund"]._get_declaration()
        assert decl.parameters_json_schema is None and isinstance(decl.parameters, types.Schema)
        assert decl.parameters.required == ["charge_id", "amount"]
        assert set(decl.parameters.properties) == {"charge_id", "amount", "reason"}


def test_run_async_returns_results_and_errors():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("google-adk")}
        ok = asyncio.run(tools["payments_get_charge"].run_async(args={"charge_id": "ch_1"}, tool_context=None))
        assert '"amount": "900.00"' in ok["result"]
        bad = asyncio.run(tools["payments_get_charge"].run_async(args={"charge_id": "nope"}, tool_context=None))
        assert json.loads(bad["error"])["error"] == "charge_not_found"
        assert [a.op for a in run.log if a.actor == "agent"] == ["get_charge", "get_charge"]


class ScriptedLlm(BaseLlm):
    """Calls two tools, then answers with whatever the tools returned."""

    model: str = "scripted"
    requests: list = []

    async def generate_content_async(self, llm_request, stream=False):
        self.requests.append(llm_request)
        responses = [p.function_response for c in llm_request.contents for p in (c.parts or [])
                     if p.function_response]
        if not responses:
            yield LlmResponse(content=types.Content(role="model", parts=[
                types.Part(function_call=types.FunctionCall(id="c1", name="payments_get_charge",
                                                            args={"charge_id": "ch_1"})),
                types.Part(function_call=types.FunctionCall(id="c2", name="payments_create_refund",
                                                            args={"charge_id": "nope", "amount": 5})),
            ]))
            return
        text = json.dumps({r.name: r.response for r in responses})
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def test_llm_agent_run_end_to_end():
    llm = ScriptedLlm(requests=[])
    with env().run() as run:
        agent = LlmAgent(name="support", model=llm, instruction="Help.", tools=run.tools("google-adk"))
        runner = InMemoryRunner(agent=agent, app_name="t")

        async def go():
            session = await runner.session_service.create_session(app_name="t", user_id="u")
            events = []
            async for ev in runner.run_async(user_id="u", session_id=session.id, new_message=types.Content(
                    role="user", parts=[types.Part(text="Check ch_1")])):
                events.append(ev)
            return events

        events = asyncio.run(go())
        final = json.loads(events[-1].content.parts[0].text)
        assert '"amount": "900.00"' in final["payments_get_charge"]["result"]
        assert json.loads(final["payments_create_refund"]["error"])["error"] == "charge_not_found"
        sent = {d.name for t in llm.requests[0].config.tools for d in t.function_declarations}
        assert {"payments_get_charge", "world_wait"} <= sent
        assert sorted(a.op for a in run.log if a.actor == "agent") == ["create_refund", "get_charge"]


def test_missing_framework_says_how_to_install(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "google.adk.tools", None)
    with env().run() as run, pytest.raises(ImportError, match=r"agentfixture\[google-adk\]"):
        run.tools("google-adk")
