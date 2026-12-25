"""OpenAI Responses API format: plain dicts, no framework needed."""

import json

from agentfixture import Env
from agentfixture.components import Payments

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def test_responses_function_tools():
    with Env.builder("x").with_(Payments(charges=CHARGES)).build().run() as run:
        tools = run.tools("openai-responses")
        raw = run.tools("raw")
        assert [t["name"] for t in tools] == [t["name"] for t in raw]
        get = next(t for t in tools if t["name"] == "payments_get_charge")
        assert set(get) == {"type", "name", "description", "parameters", "strict"}
        assert get["type"] == "function" and get["strict"] is False
        assert get["parameters"] == next(t for t in raw if t["name"] == "payments_get_charge")["input_schema"]
        get["parameters"]["properties"].clear()  # a copy: changing it doesn't touch the run
        assert run.tools("openai-responses")[2]["parameters"]["properties"]
        assert "world_wait" not in {t["name"] for t in run.tools("openai-responses", include_world_tools=False)}
        # a function_call item from the API goes straight to run.handle
        item = {"type": "function_call", "name": "payments_get_charge", "arguments": '{"charge_id": "ch_1"}'}
        assert json.loads(run.handle(item["name"], json.loads(item["arguments"])).content)["id"] == "ch_1"
