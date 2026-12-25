"""run.tools("dspy"): real dspy.Tools, called directly and from dspy.ReAct on DSPy's DummyLM (no LM calls)."""

import asyncio

import pytest

dspy = pytest.importorskip("dspy")

from agentfixture import Env  # noqa: E402
from agentfixture.components import CRM, Payments  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("dspy").with_(Payments(charges=CHARGES)).with_(CRM()).build()


def agent_ops(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


def test_tools_carry_the_schema():
    with env().run() as run:
        raw = {t["name"]: t for t in run.tools("raw")}
        tools = {t.name: t for t in run.tools("dspy")}
        assert all(isinstance(t, dspy.Tool) for t in tools.values()) and list(tools) == list(raw)
        refund = tools["payments_create_refund"]
        assert refund.desc == raw["payments_create_refund"]["description"]
        assert refund.args == raw["payments_create_refund"]["input_schema"]["properties"]
        if hasattr(refund, "as_function_tool"):  # DSPy 3.5+ declares tools to models natively
            declared = refund.as_function_tool().parameters
            assert declared["properties"] == refund.args and declared["required"] == ["charge_id", "amount"]
        assert tools["world_time"].args == {}
        assert "world_wait" not in {t.name for t in run.tools("dspy", include_world_tools=False)}


def test_optional_arguments_without_a_default_stay_optional():
    from types import SimpleNamespace

    from agentfixture.integrations import tools_for

    class OneTool:
        _started = True

        def tools(self, format="raw", include_world_tools=True):
            return [{"name": "find", "description": "Find.", "input_schema": {
                "type": "object", "required": ["q"],
                "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}}}}]

        def handle(self, name, args):
            return SimpleNamespace(content=str(sorted(args.items())), is_error=False)

    (find,) = tools_for(OneTool(), "dspy")
    assert find.args["limit"] == {"type": "integer", "default": None}
    if hasattr(find, "as_function_tool"):
        assert find.as_function_tool().parameters["required"] == ["q"]
    assert find(q="x", limit=3) == "[('limit', 3), ('q', 'x')]"
    assert find(q="x") == "[('q', 'x')]"


def test_calling_tools_directly():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("dspy")}
        assert '"amount": "900.00"' in tools["payments_get_charge"](charge_id="ch_1")
        assert "charge_not_found" in asyncio.run(tools["payments_get_charge"].acall(charge_id="nope"))
        assert '"status": "succeeded"' in tools["payments_create_refund"](charge_id="ch_1", amount="2.50")
        assert "error" in tools["payments_create_refund"](charge_id="ch_1")  # the run reports the missing amount
        with pytest.raises(ValueError, match="charge_id"):
            tools["payments_get_charge"](charge_id=5)  # DSPy's own schema check; ReAct hands it to the model as text
        created = tools["crm_create_record"](object="Account", values={"Name": "Acme"})
        assert "Acme" in created and "error" not in created
        assert [op for op, _ in agent_ops(run)] == ["get_charge", "get_charge", "create_refund", "create_refund",
                                                    "create_record"]


STEPS = [("payments_get_charge", {"charge_id": "ch_1"}),
         ("payments_create_refund", {"charge_id": "ch_1", "amount": 25}),
         ("payments_get_charge", {"charge_id": "nope"}),
         ("payments_get_charge", {"charge_id": 7})]  # DSPy itself rejects this one: not a string


def native(agent):
    """DSPy 3.5+ ReAct: tool calls (several per turn) and a submit tool. Before: one tool per turn, then extract."""
    return "tool_calls" in agent.react.signature.output_fields


def react_lm(agent):
    from dspy.utils import DummyLM

    if native(agent):
        def calls(*items):
            return {"tool_calls": [{"name": n, "args": a} for n, a in items]}

        return DummyLM([
            {"next_thought": "Look it up.", "tool_calls": calls(STEPS[0])},
            {"next_thought": "Refund it.", "tool_calls": calls(*STEPS[1:])},
            {"next_thought": "Done.", "tool_calls": calls(("submit", {"answer": "Refunded 25."}))},
        ])
    steps = [*STEPS, ("finish", {})]  # DSPy < 3.5
    return DummyLM([*({"next_thought": "Next.", "next_tool_name": n, "next_tool_args": a} for n, a in steps),
                    {"reasoning": "Done.", "answer": "Refunded 25."}])


def check(run, agent, pred):
    assert pred.answer == "Refunded 25."
    assert agent_ops(run) == [(n.removeprefix("payments_"), a) for n, a in STEPS[:3]]
    if native(agent):
        results = [(r.value, r.is_error) for turn in pred.history.messages
                   for r in turn["tool_calls"].tool_call_results.tool_call_results]
    else:  # DSPy < 3.5
        results = [(v, str(v).startswith("Execution error")) for k, v in pred.trajectory.items()
                   if k.startswith("observation_")]
    assert '"amount": "900.00"' in results[0][0]
    assert "charge_not_found" in results[2][0]  # a tool error reaches the model as text
    assert results[3][1] and "charge_id" in results[3][0]  # so does a bad argument


def test_react_end_to_end():
    with env().run() as run:
        agent = dspy.ReAct("question -> answer", tools=run.tools("dspy", include_world_tools=False))
        with dspy.context(lm=react_lm(agent)):
            check(run, agent, agent(question="Refund 25 on ch_1"))


def test_react_async_end_to_end():
    with env().run() as run:
        agent = dspy.ReAct("question -> answer", tools=run.tools("dspy", include_world_tools=False))

        async def go():
            with dspy.context(lm=react_lm(agent)):
                return await agent.acall(question="Refund 25 on ch_1")

        check(run, agent, asyncio.run(go()))
