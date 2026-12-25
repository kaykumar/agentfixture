"""Agno: run.tools("agno") gives agno Functions wired to the live run (real Agno agent, a scripted model)."""

import asyncio
import json
import os
from dataclasses import dataclass, field

import pytest

os.environ.setdefault("AGNO_TELEMETRY", "false")  # offline
pytest.importorskip("agno")

from agno.agent import Agent  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402
from agno.tools import Function  # noqa: E402
from agno.tools.function import FunctionCall  # noqa: E402

from agentfixture import Component, Env, tool  # noqa: E402
from agentfixture.components import Payments  # noqa: E402
from agentfixture.spec import ToolSpec  # noqa: E402

ODD = {"type": "object", "properties": {"with-dash": {"type": "string"}, "agent": {"type": "string"},
                                        "n": {"type": "integer", "default": 1}}, "required": ["with-dash"]}


class Odd(Component):
    """A tool whose argument names aren't Python identifiers, or are names Agno injects into."""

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
    return Env.builder("agno").with_(Payments(charges=charges), Odd("odd")).build()


def agent_calls(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


@dataclass
class ScriptedModel(Model):
    """Returns the scripted responses in order."""

    id: str = "scripted"
    name: str = "Scripted"
    provider: str = "scripted"
    turns: list = field(default_factory=list)
    seen: list = field(default_factory=list)

    def invoke(self, *args, **kwargs):
        self.seen.append(kwargs)
        return self.turns.pop(0)

    async def ainvoke(self, *args, **kwargs):
        return self.invoke(*args, **kwargs)

    def invoke_stream(self, *args, **kwargs):  # pragma: no cover - not streamed here
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(self, *args, **kwargs):  # pragma: no cover - not streamed here
        yield self.invoke(*args, **kwargs)

    def _parse_provider_response(self, response, **kwargs):  # pragma: no cover - invoke already returns one
        return response

    def _parse_provider_response_delta(self, response):  # pragma: no cover
        return response


def tool_turn():
    calls = [("c1", "payments_create_refund", {"charge_id": "ch_1", "amount": 5}),
             ("c2", "payments_get_charge", {"charge_id": "nope"}),
             ("c3", "odd_echo", {"with-dash": "x", "agent": "not injected"})]
    return ModelResponse(role="assistant", tool_calls=[
        {"id": c, "type": "function", "function": {"name": n, "arguments": json.dumps(a)}} for c, n, a in calls])


EXPECTED = [("create_refund", {"charge_id": "ch_1", "amount": 5}), ("get_charge", {"charge_id": "nope"}),
            ("echo", {"payload": {"with-dash": "x", "agent": "not injected"}})]


def test_tools_are_agno_functions_with_the_run_schema():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("agno", include_world_tools=False, requires_confirmation=False)}
        assert "world_wait" not in tools and all(isinstance(t, Function) for t in tools.values())
        odd = tools["odd_echo"]
        assert odd.parameters == ODD and odd.description == "Echo the arguments back."
        assert odd.to_dict()["parameters"] == ODD
        call = FunctionCall(function=tools["payments_get_charge"], arguments={"charge_id": "nope"})
        call.execute()
        assert "charge_not_found" in call.result  # tool errors are text, not exceptions


def test_an_agno_agent_calls_the_run():
    with env().run() as run:
        model = ScriptedModel(turns=[tool_turn(), ModelResponse(role="assistant", content="Refunded 5.")])
        out = Agent(model=model, tools=run.tools("agno"), telemetry=False).run("Refund 5 on ch_1.")
        assert out.content == "Refunded 5."
        assert agent_calls(run) == EXPECTED
        results = {t.tool_name: t.result for t in out.tools}
        assert "charge_not_found" in results["payments_get_charge"]
        offered = {t["function"]["name"]: t["function"] for t in model.seen[0]["tools"]}
        assert offered["odd_echo"]["parameters"] == ODD and "world_wait" in offered


def test_an_agno_agent_calls_the_run_async():
    with env().run() as run:
        model = ScriptedModel(turns=[tool_turn(), ModelResponse(role="assistant", content="Done.")])
        out = asyncio.run(Agent(model=model, tools=run.tools("agno"), telemetry=False).arun("Refund 5 on ch_1."))
        assert out.content == "Done." and agent_calls(run) == EXPECTED
