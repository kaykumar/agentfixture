"""Strands Agents: run.tools("strands") gives PythonAgentTools with explicit specs, wired to the live run."""

import json

import pytest

pytest.importorskip("strands")

from strands import Agent  # noqa: E402
from strands.models.model import Model  # noqa: E402
from strands.tools import PythonAgentTool  # noqa: E402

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
    return Env.builder("strands").with_(Payments(charges=charges), Odd("odd")).build()


def agent_calls(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


def tool_turn(calls):
    events = [{"messageStart": {"role": "assistant"}}]
    for cid, name, args in calls:
        events += [{"contentBlockStart": {"start": {"toolUse": {"toolUseId": cid, "name": name}}}},
                   {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}},
                   {"contentBlockStop": {}}]
    return events + [{"messageStop": {"stopReason": "tool_use"}}]


def text_turn(text):
    return [{"messageStart": {"role": "assistant"}}, {"contentBlockStart": {"start": {}}},
            {"contentBlockDelta": {"delta": {"text": text}}}, {"contentBlockStop": {}},
            {"messageStop": {"stopReason": "end_turn"}}]


class ScriptedModel(Model):
    """Streams the scripted turns in order (Bedrock-style stream events, which Strands uses everywhere)."""

    def __init__(self, turns):
        self.turns, self.specs, self.messages = list(turns), [], []

    def update_config(self, **config):  # pragma: no cover - not configured here
        pass

    def get_config(self):  # pragma: no cover
        return {}

    async def structured_output(self, *args, **kwargs):  # pragma: no cover - not used here
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.specs.append(tool_specs)
        self.messages.append(json.loads(json.dumps(messages, default=str)))
        for event in self.turns.pop(0):
            yield event


def test_tools_have_explicit_specs():
    with env().run() as run:
        tools = {t.tool_name: t for t in run.tools("strands", include_world_tools=False)}
        assert "world_wait" not in tools and all(isinstance(t, PythonAgentTool) for t in tools.values())
        spec = tools["odd_echo"].tool_spec
        assert spec["name"] == "odd_echo" and spec["description"] == "Echo the arguments back."
        assert spec["inputSchema"]["json"] == ODD


def test_options_are_rejected():
    with env().run() as run, pytest.raises(TypeError, match="takes no options"):
        run.tools("strands", record_direct_tool_call=False)


def test_a_strands_agent_calls_the_run():
    calls = [("c1", "payments_create_refund", {"charge_id": "ch_1", "amount": 5}),
             ("c2", "payments_get_charge", {"charge_id": "nope"}), ("c3", "odd_echo", {"with-dash": "x"})]
    with env().run() as run:
        model = ScriptedModel([tool_turn(calls), text_turn("Refunded 5.")])
        agent = Agent(model=model, tools=run.tools("strands"), callback_handler=None)
        assert str(agent("Refund 5 on ch_1.")).strip() == "Refunded 5."
        # one turn's tool calls may run concurrently, so compare without order
        assert sorted(agent_calls(run), key=repr) == sorted([("create_refund", {"charge_id": "ch_1", "amount": 5}),
                                                             ("get_charge", {"charge_id": "nope"}),
                                                             ("echo", {"payload": {"with-dash": "x"}})], key=repr)
        results = {r["toolResult"]["toolUseId"]: r["toolResult"] for r in model.messages[1][-1]["content"]}
        assert results["c1"]["status"] == "success" and results["c2"]["status"] == "error"
        assert "charge_not_found" in results["c2"]["content"][0]["text"]  # the error reaches the model as text
        assert json.loads(results["c3"]["content"][0]["text"]) == {"with-dash": "x"}
        offered = {s["name"]: s for s in model.specs[0]}
        assert "world_wait" in offered and set(offered["odd_echo"]["inputSchema"]["json"]["properties"]) == set(
            ODD["properties"])
        # Direct calls go through Strands' own tool path too.
        direct = agent.tool.payments_get_charge(charge_id="ch_1")
        assert direct["status"] == "success" and '"amount": "900.00"' in direct["content"][0]["text"]
