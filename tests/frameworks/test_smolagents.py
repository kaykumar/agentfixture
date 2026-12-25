"""smolagents adapter: generated Tool classes, direct calls, and real agent runs with offline fake models."""

import json

import pytest

pytest.importorskip("smolagents")

from smolagents import CodeAgent, Tool, ToolCallingAgent  # noqa: E402
from smolagents.models import ChatMessage, ChatMessageToolCall, ChatMessageToolCallFunction, Model  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import CRM, Payments  # noqa: E402
from agentfixture.integrations import AgentTool  # noqa: E402
from agentfixture.integrations.smolagents import _identifier, _input, _tool_class  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("x").with_(Payments(charges=CHARGES), CRM()).build()


def test_tools_are_valid_smolagents_tools():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("smolagents")}
        raw = {t["name"] for t in run.tools("raw")}
        assert set(tools) == raw and all(isinstance(t, Tool) for t in tools.values())
        refund = tools["payments_create_refund"]
        assert refund.output_type == "string" and type(refund).__name__ == "PaymentsCreateRefundTool"
        assert refund.inputs["amount"]["type"] == ["number", "string", "integer"] and "nullable" not in refund.inputs["amount"]
        assert refund.inputs["reason"]["nullable"] is True
        assert tools["crm_create_record"].inputs["values"]["type"] == "object"
        assert tools["crm_list_records"].inputs["fields"] == {"type": "array", "description": "fields",
                                                              "nullable": True}
        assert "world_wait" not in {t.name for t in run.tools("smolagents", include_world_tools=False)}
        assert "def payments_get_charge(charge_id: string) -> string:" in tools["payments_get_charge"].to_code_prompt()


def test_direct_calls_keywords_positions_and_errors():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("smolagents")}
        get = tools["payments_get_charge"]
        assert '"amount": "900.00"' in get(charge_id="ch_1") and get("ch_1") == get({"charge_id": "ch_1"})
        assert json.loads(get("nope"))["error"] == "charge_not_found"
        assert json.loads(get())["error"] == "invalid_arguments"
        assert json.loads(get("a", "b"))["error"] == "invalid_arguments"
        assert '"status"' in tools["payments_create_refund"]("ch_1", 5)  # optional reason left out
        assert [a.op for a in run.log if a.actor == "agent"] == ["get_charge"] * 4 + ["create_refund"]


def test_odd_property_and_tool_names_get_safe_identifiers():
    schema = {"type": "object", "properties": {
        "from": {"type": "string", "description": "Sender."}, "with-dash": {"type": "integer"},
        "1st": {"type": ["string", "null"]}, "kind": {"type": "string", "enum": ["a", "b"]},
        "self": {"type": "boolean"}, "blob": "not a dict",
    }, "required": ["from", "1st"]}

    class FakeRun:
        calls = []

        def handle(self, name, args):
            self.calls.append((name, args))

            class R:
                content = json.dumps(args)
            return R()

    run = FakeRun()
    tool = _tool_class(AgentTool(run, "my-tool.v2", "Does things.", schema))()
    assert tool.name == "my_tool_v2"
    assert set(tool.inputs) == {"from_", "with_dash", "_1st", "kind", "self_", "blob"}
    assert tool.inputs["_1st"] == {"type": "string", "description": "1st (the '1st' field)", "nullable": True}
    assert "(the 'from' field)" in tool.inputs["from_"]["description"]
    assert "One of: a, b." in tool.inputs["kind"]["description"] and tool.inputs["blob"]["type"] == "any"
    out = json.loads(tool("me", None, with_dash=3, self_=True))
    assert out == {"from": "me", "1st": None, "with-dash": 3, "self": True}
    assert _identifier("class") == "class_" and _identifier("") == "_" and _identifier("a", {"a"}) == "a_"


def test_input_type_mapping():
    assert _input({"type": "string"}) == ("string", False)
    assert _input({"type": ["integer", "null"]}) == ("integer", True)
    assert _input({"anyOf": [{"type": "string"}, {"type": "null"}]}) == ("string", True)
    assert _input({"anyOf": [{"type": "number"}, {"type": "string"}]}) == (["number", "string", "integer"], False)
    assert _input({"oneOf": [{"type": "integer"}, {}, {"type": "null"}]}) == ("any", True)
    assert _input({"type": "null"}) == ("null", True)
    assert _input({"type": "date"}) == ("any", False)
    assert _input({"enum": ["a"]}) == ("any", False)
    assert _input("nope") == ("any", False)


class ScriptedModel(Model):
    """Returns pre-written assistant messages, one per step."""

    def __init__(self, replies):
        super().__init__(model_id="scripted")
        self.replies = list(replies)

    def generate(self, messages, stop_sequences=None, response_format=None, tools_to_call_from=None, **kwargs):
        reply = self.replies.pop(0)
        if isinstance(reply, ChatMessage):
            return reply
        return ChatMessage(role="assistant", content=reply)


def test_code_agent_run_end_to_end():
    code = (
        "Thought: look up the charge, try a bad refund, then answer.\n<code>\n"
        "charge = payments_get_charge(charge_id='ch_1')\n"
        "bad = payments_create_refund('nope', 5)\n"
        "final_answer(charge + '|' + bad)\n</code>"
    )
    with env().run() as run:
        agent = CodeAgent(tools=run.tools("smolagents"), model=ScriptedModel([code]), max_steps=2)
        charge, bad = agent.run("Check ch_1").split("|")
        assert json.loads(charge)["amount"] == "900.00"
        assert json.loads(bad)["error"] == "charge_not_found"
        assert [(a.op, a.error is None) for a in run.log if a.actor == "agent"] == [("get_charge", True),
                                                                                  ("create_refund", False)]


def test_tool_calling_agent_run_end_to_end():
    def tool_call(name, args, n):
        return ChatMessage(role="assistant", content="", tool_calls=[ChatMessageToolCall(
            id=f"c{n}", type="function", function=ChatMessageToolCallFunction(name=name, arguments=args))])

    replies = [tool_call("payments_create_refund", {"charge_id": "ch_1", "amount": 100}, 1),
               tool_call("final_answer", {"answer": "done"}, 2)]
    with env().run() as run:
        agent = ToolCallingAgent(tools=run.tools("smolagents"), model=ScriptedModel(replies), max_steps=3)
        assert agent.run("Refund $100 on ch_1") == "done"
        assert [(a.op, a.error) for a in run.log if a.actor == "agent"] == [("create_refund", None)]


def test_missing_framework_says_how_to_install(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "smolagents", None)
    with env().run() as run, pytest.raises(ImportError, match=r"agentfixture\[smolagents\]"):
        run.tools("smolagents")
