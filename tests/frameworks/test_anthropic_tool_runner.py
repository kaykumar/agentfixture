"""run.tools("anthropic-tool-runner"): the anthropic SDK's beta tool runner, against a fake API (no network)."""

import asyncio
import json

import pytest

anthropic = pytest.importorskip("anthropic")
httpx = pytest.importorskip("httpx2")  # the transport the installed anthropic SDK is built on

from agentfixture.demo import build_env  # noqa: E402


def _message(content, stop_reason):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test", "content": content,
            "stop_reason": stop_reason, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}


class FakeAPI:
    """First reply: two tool calls (one fails). Second reply: done. Records each request body."""

    def __init__(self):
        self.requests = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        if len(self.requests) == 1:
            return httpx.Response(200, json=_message([
                {"type": "tool_use", "id": "tu_1", "name": "payments_get_charge", "input": {"charge_id": "ch_77"}},
                {"type": "tool_use", "id": "tu_2", "name": "payments_get_charge", "input": {"charge_id": "nope"}},
            ], "tool_use"))
        return httpx.Response(200, json=_message([{"type": "text", "text": "done"}], "end_turn"))

    def tool_results(self):
        return {b["tool_use_id"]: b for m in self.requests[1]["messages"] if m["role"] == "user"
                for b in (m["content"] if isinstance(m["content"], list) else []) if b.get("type") == "tool_result"}


def _check(run, api):
    sent = {t["name"]: t for t in api.requests[0]["tools"]}
    raw = {t["name"]: t for t in run.tools(format="raw")}
    assert set(sent) == set(raw)
    assert sent["payments_get_charge"]["input_schema"] == raw["payments_get_charge"]["input_schema"]
    results = api.tool_results()
    assert not results["tu_1"].get("is_error") and "900.00" in json.dumps(results["tu_1"]["content"])
    assert results["tu_2"]["is_error"] is True and "charge_not_found" in json.dumps(results["tu_2"]["content"])
    assert run.actions.where(actor="agent", op="get_charge").count() == 2


def test_sync_tool_runner():
    api = FakeAPI()
    client = anthropic.Anthropic(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(api)))
    with build_env().run(seed=1) as run:
        runner = client.beta.messages.tool_runner(model="claude-test", max_tokens=100, tools=run.tools("anthropic-tool-runner"),
                                                  messages=[{"role": "user", "content": "check ch_77"}])
        final = runner.until_done()
        assert final.content[0].text == "done"
        _check(run, api)


def test_async_tool_runner():
    api = FakeAPI()

    async def handler(request):
        return api(request)

    client = anthropic.AsyncAnthropic(api_key="test",
                                      http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with build_env().run(seed=1) as run:
        tools = run.tools("anthropic-tool-runner", asynchronous=True)

        async def go():
            runner = client.beta.messages.tool_runner(model="claude-test", max_tokens=100, tools=tools,
                                                      messages=[{"role": "user", "content": "check ch_77"}])
            return await runner.until_done()

        assert asyncio.run(go()).content[0].text == "done"
        _check(run, api)


def test_without_world_tools_and_odd_input():
    with build_env().run(seed=1) as run:
        tools = {t.name: t for t in run.tools("anthropic-tool-runner", include_world_tools=False)}
        assert "world_wait" not in tools
        with pytest.raises(anthropic.lib.tools.ToolError, match="invalid_arguments|missing"):
            tools["payments_get_charge"].call("not a dict")
