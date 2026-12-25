"""CrewAI: run.tools("crewai") gives BaseTool objects wired to the live run (real CrewAI, a scripted LLM)."""

import asyncio
import json
import os

import pytest

for _var, _value in (("CREWAI_DISABLE_TELEMETRY", "true"), ("CREWAI_TRACING_ENABLED", "false"),
                     ("OTEL_SDK_DISABLED", "true")):
    os.environ.setdefault(_var, _value)  # offline: no telemetry or tracing calls home
pytest.importorskip("crewai")

from crewai import Agent, Crew, Task  # noqa: E402
from crewai.llms.base_llm import BaseLLM  # noqa: E402
from crewai.tools import BaseTool  # noqa: E402
from crewai.tools.base_tool import never_cached  # noqa: E402
from crewai.utilities.agent_utils import convert_tools_to_openai_schema  # noqa: E402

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
    return Env.builder("crew").with_(Payments(charges=charges), Odd("odd")).build()


def agent_calls(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


class ScriptedLLM(BaseLLM):
    """Returns the scripted turns in order: a list of tool calls, or the final answer."""

    turns: list = []
    seen: list = []

    def call(self, messages, tools=None, callbacks=None, available_functions=None, from_task=None, from_agent=None,
             response_model=None):
        self.seen.append({"messages": list(messages), "tools": tools})
        return self.turns.pop(0)

    def supports_function_calling(self):
        return True


def fn_call(cid, name, args):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_tools_are_crewai_tools_with_the_run_schema():
    with env().run() as run:
        tools = {t.name: t for t in run.tools("crewai", include_world_tools=False)}
        assert "world_wait" not in tools and all(isinstance(t, BaseTool) for t in tools.values())
        get = tools["payments_get_charge"]
        assert get.args_schema.model_json_schema()["required"] == ["charge_id"]
        assert never_cached(get)  # the world changes between calls: CrewAI must never answer from its cache
        assert '"amount": "900.00"' in get.run(charge_id="ch_1")
        assert "charge_not_found" in get.run(charge_id="nope")  # errors are text, not exceptions
        assert asyncio.run(get.arun(charge_id="ch_1")).startswith("{")
        assert get.to_structured_tool().invoke({"charge_id": "ch_1"}).startswith("{")
        # Aliased argument names reach the run with their original spelling, on every CrewAI path.
        odd = tools["odd_echo"]
        assert json.loads(odd.run(**{"with-dash": "a", "json": "b"})) == {"with-dash": "a", "json": "b", "n": 1}
        assert json.loads(asyncio.run(odd.arun(**{"with-dash": "a"}))) == {"with-dash": "a", "n": 1}
        assert json.loads(odd._run(field_0="a", n=2)) == {"with-dash": "a", "n": 2}
        assert json.loads(odd._run(n="not a number")) == {"n": "not a number"}  # left for the run to judge
        schemas, _, _ = convert_tools_to_openai_schema(list(tools.values()))
        params = {s["function"]["name"]: s["function"]["parameters"] for s in schemas}
        assert set(params["odd_echo"]["properties"]) == {"with-dash", "json", "n"}
        assert len([a for a in run.log if a.actor == "agent"]) == 8


def test_options_reach_each_tool():
    with env().run() as run:
        tools = run.tools("crewai", max_usage_count=3, result_as_answer=True)
        assert all(t.max_usage_count == 3 and t.result_as_answer for t in tools)


def test_a_crew_calls_the_run_through_native_tool_calling():
    llm = ScriptedLLM(model="scripted")
    llm.turns = [
        [fn_call("c1", "payments_create_refund", {"charge_id": "ch_1", "amount": 5})],
        [fn_call("c2", "payments_get_charge", {"charge_id": "nope"}), fn_call("c3", "odd_echo", {"with-dash": "x"})],
        "Refunded 5.",
    ]
    llm.seen = []
    with env().run() as run:
        agent = Agent(role="Support", goal="Handle refunds", backstory="Careful.", tools=run.tools("crewai"), llm=llm)
        task = Task(description="Refund 5 on ch_1.", expected_output="A short answer.", agent=agent)
        result = Crew(agents=[agent], tasks=[task]).kickoff()
        assert str(result) == "Refunded 5."
        calls = agent_calls(run)  # CrewAI may run one turn's tool calls in parallel, so order can vary
        assert len(calls) == 3 and all(c in calls for c in [
            ("create_refund", {"charge_id": "ch_1", "amount": 5, "reason": ""}),
            ("get_charge", {"charge_id": "nope"}),
            ("echo", {"payload": {"with-dash": "x", "n": 1}})])
        assert run["payments"].refunds.count() == 1
        offered = {t["function"]["name"] for t in llm.seen[0]["tools"]}
        assert {"payments_create_refund", "odd_echo", "world_wait"} <= offered
        seen_by_model = json.dumps(llm.seen[-1]["messages"], default=str)
        assert "charge_not_found" in seen_by_model and "with-dash" in seen_by_model
