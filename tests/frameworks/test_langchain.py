"""run.tools("langchain") / ("langgraph"): real langchain-core and LangGraph, a scripted chat model, no network."""

import asyncio
import json
import warnings
from types import SimpleNamespace

import pytest

pytest.importorskip("langchain_core")

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402
from langchain_core.tools import StructuredTool  # noqa: E402
from langchain_core.utils.function_calling import convert_to_openai_tool  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import Payments  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("lc").with_(Payments(charges=CHARGES)).build()


def agent_ops(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


class ScriptedModel(GenericFakeChatModel):
    """Replies with the scripted messages in turn; tool calls come from the script, as from a real model."""

    def bind_tools(self, tools, **kwargs):
        self.__dict__.setdefault("bound", []).append([convert_to_openai_tool(t)["function"]["name"] for t in tools])
        return self


def script():
    return ScriptedModel(messages=iter([
        AIMessage(content="", tool_calls=[
            {"name": "payments_get_charge", "args": {"charge_id": "ch_1"}, "id": "c1", "type": "tool_call"}]),
        AIMessage(content="", tool_calls=[
            {"name": "payments_create_refund", "args": {"charge_id": "ch_1", "amount": 25}, "id": "c2",
             "type": "tool_call"},
            {"name": "payments_get_charge", "args": {"charge_id": "nope"}, "id": "c3", "type": "tool_call"}]),
        AIMessage(content="Refunded 25."),
    ]))


def check_agent_run(run, messages):
    ops = agent_ops(run)  # the second turn's two calls may run in parallel, in any order
    assert ops[0] == ("get_charge", {"charge_id": "ch_1"}) and len(ops) == 3
    assert ("create_refund", {"charge_id": "ch_1", "amount": 25}) in ops
    assert ("get_charge", {"charge_id": "nope"}) in ops
    tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
    assert '"amount": "900.00"' in tool_msgs[0].content
    assert "charge_not_found" in tool_msgs[2].content  # the tool error reached the model as text
    assert messages[-1].content == "Refunded 25."
    assert run["payments"].refunds.count() == 1


def test_tools_are_structured_tools_with_the_exact_schema():
    with env().run() as run:
        raw = {t["name"]: t for t in run.tools("raw")}
        tools = run.tools("langchain")
        assert all(isinstance(t, StructuredTool) for t in tools)
        assert [t.name for t in tools] == list(raw)
        refund = {t.name: t for t in tools}["payments_create_refund"]
        fn = convert_to_openai_tool(refund)["function"]
        assert fn["description"] == raw["payments_create_refund"]["description"]
        assert fn["parameters"] == raw["payments_create_refund"]["input_schema"]
        assert refund.args == raw["payments_create_refund"]["input_schema"]["properties"]
        assert {t.name for t in run.tools("langgraph", include_world_tools=False)} == set(raw) - {"world_wait",
                                                                                                  "world_time"}
        assert all(t.tags == ["x"] for t in run.tools("langchain", tags=["x"]))  # options reach StructuredTool
        assert {t.name: t for t in tools}["world_time"].args == {}  # a schema without "properties" still works


def test_every_way_langchain_passes_arguments():
    with env().run() as run:
        get = {t.name: t for t in run.tools("langchain")}["payments_get_charge"]
        assert '"amount": "900.00"' in get.invoke({"charge_id": "ch_1"})
        assert '"amount": "900.00"' in get.invoke('{"charge_id": "ch_1"}')  # a JSON string
        assert '"amount": "900.00"' in get.invoke("ch_1")  # a bare string fills the only argument
        assert '"amount": "900.00"' in get.run({"charge_id": "ch_1"})
        msg = get.invoke({"name": "payments_get_charge", "args": {"charge_id": "nope"}, "id": "t1",
                          "type": "tool_call"})
        assert isinstance(msg, ToolMessage) and msg.tool_call_id == "t1" and "charge_not_found" in msg.content
        assert '"amount": "900.00"' in asyncio.run(get.ainvoke({"charge_id": "ch_1"}))
        assert '"amount": "900.00"' in asyncio.run(get.arun('{"charge_id": "ch_1"}'))
        assert [op for op, _ in agent_ops(run)] == ["get_charge"] * 7


class OddRun:
    """A stand-in run whose tool has argument names that clash with Python or with StructuredTool's keywords."""

    _started = True
    SCHEMA = {"type": "object", "required": ["json"], "properties": {
        k: {"type": "string"} for k in ("json", "with-dash", "config", "run_manager", "callbacks", "plain")}}

    def __init__(self):
        self.calls = []

    def tools(self, format="raw", include_world_tools=True):
        return [{"name": "echo", "description": "Echo the arguments.", "input_schema": self.SCHEMA}]

    def handle(self, name, args):
        self.calls.append(args)
        return SimpleNamespace(content=json.dumps(args), is_error=False)


def test_awkward_argument_names_arrive_unchanged():
    from agentfixture.integrations import tools_for

    run = OddRun()
    (echo,) = tools_for(run, "langchain")
    args = {"json": "j", "with-dash": "d", "config": "c", "run_manager": "r", "callbacks": "cb", "plain": "p"}
    assert json.loads(echo.invoke(args)) == args
    msg = asyncio.run(echo.ainvoke({"name": "echo", "args": args, "id": "1", "type": "tool_call"}))
    assert json.loads(msg.content) == args and run.calls[-1] == args
    echo.invoke("not json")  # several arguments: the run gets {"input": ...} and its validation explains
    assert run.calls[-1] == {"input": "not json"}


def test_create_agent_end_to_end():
    agents = pytest.importorskip("langchain.agents")
    with env().run() as run:
        model = script()
        agent = agents.create_agent(model, run.tools("langchain"))
        out = agent.invoke({"messages": [HumanMessage("Refund 25 on ch_1")]})
        assert "payments_create_refund" in model.bound[0]
        check_agent_run(run, out["messages"])


def test_langgraph_create_react_agent_async():
    prebuilt = pytest.importorskip("langgraph.prebuilt")
    with env().run() as run:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # create_react_agent is deprecated in favour of langchain's create_agent
            agent = prebuilt.create_react_agent(script(), run.tools("langgraph"))
        out = asyncio.run(agent.ainvoke({"messages": [HumanMessage("Refund 25 on ch_1")]}))
        check_agent_run(run, out["messages"])


def tool_graph(tools):
    prebuilt = pytest.importorskip("langgraph.prebuilt")
    from langgraph.graph import END, START, MessagesState, StateGraph

    graph = StateGraph(MessagesState)
    graph.add_node("tools", prebuilt.ToolNode(tools))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    return graph.compile()


def test_tool_node():
    with env().run() as run:
        node = tool_graph(run.tools("langgraph"))
        call = AIMessage(content="", tool_calls=[
            {"name": "payments_get_charge", "args": {"charge_id": "ch_1"}, "id": "a", "type": "tool_call"},
            {"name": "payments_create_refund", "args": {"charge_id": "ch_1", "amount": "1.50"}, "id": "b",
             "type": "tool_call"}])
        out = node.invoke({"messages": [call]})
        assert [m.tool_call_id for m in out["messages"][1:]] == ["a", "b"]
        assert '"status": "succeeded"' in out["messages"][2].content
        bad = AIMessage(content="", tool_calls=[
            {"name": "payments_create_refund", "args": {"charge_id": "ch_1"}, "id": "c", "type": "tool_call"}])
        msg = asyncio.run(node.ainvoke({"messages": [bad]}))["messages"][-1]
        assert "error" in msg.content  # a missing argument is a tool error the model can read, not a crash
        assert [op for op, _ in agent_ops(run)] == ["get_charge", "create_refund", "create_refund"]
