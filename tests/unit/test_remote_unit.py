"""Remote's offline parts: config, variable expansion, metadata, results and state semantics (no server needed)."""

import copy
import warnings

import pytest

from agentfixture import Env
from agentfixture.components import Payments
from agentfixture.remote import (
    Remote,
    RemoteError,
    RemoteStateWarning,
    _content_value,
    _error_from,
    expand,
    referenced_vars,
)
from agentfixture.spec import ToolSpec


def test_expand_and_referenced_vars():
    env = {"A": "1", "B": "two"}
    assert expand("x-${A}-${B}", env) == "x-1-two"
    assert expand("${MISSING:-fallback}", env) == "fallback"
    assert expand({"k": ["${A}", 3]}, env) == {"k": ["1", 3]}
    with pytest.raises(RemoteError, match="MISSING is not set .needed by thing"):
        expand("${MISSING}", env, where="thing")
    with pytest.raises(RemoteError, match="MISSING is not set$"):
        expand("${MISSING}", env)
    assert referenced_vars(["${A}", {"h": "Bearer ${B} ${A}"}, ("${C:-x}",), 5]) == ["A", "B", "C"]


def test_constructor_checks():
    with pytest.raises(ValueError, match="exactly one"):
        Remote("x")
    with pytest.raises(ValueError, match="exactly one"):
        Remote("x", command=["a"], url="http://h")
    with pytest.raises(ValueError, match="mode"):
        Remote("x", command=["a"], mode="sim")
    with pytest.raises(ValueError, match="empty"):
        Remote("x", command=[])


def test_connection_shapes(monkeypatch):
    monkeypatch.setenv("KEY", "sk_test_1")
    r = Remote("pay", command=["srv", "--key=${KEY}"], env={"K": "${KEY}"}, cwd="/tmp", mode="real")
    assert r.connection() == {"type": "stdio", "command": "srv", "args": ["--key=sk_test_1"], "env": {"K": "sk_test_1"},
                              "cwd": "/tmp"}
    assert r.connection(expand_vars=False)["env"] == {"K": "${KEY}"}
    assert r.credential_vars == ["KEY"]
    h = Remote("crm", url="https://crm.example.test/mcp", headers={"Authorization": "Bearer ${KEY}"})
    assert h.connection() == {"type": "http", "url": "https://crm.example.test/mcp",
                              "headers": {"Authorization": "Bearer sk_test_1"}}
    assert Remote("crm", url="http://localhost/mcp").connection() == {"type": "http", "url": "http://localhost/mcp"}
    assert Remote("s", command=["srv"]).connection() == {"type": "stdio", "command": "srv", "args": []}


def test_deepcopy_gives_a_fresh_unconnected_proxy():
    r = Remote("pay", command=["srv"], mode="real", tools={"t": {"risk": "money"}}, hide=["admin_*"], timeout=5,
               defaults=[ToolSpec("get", "", {}, mutating=False)])
    c = copy.deepcopy(r)
    assert c is not r and c.mode == "real" and c.overrides == {"t": {"risk": "money"}} and c.hide == ["admin_*"]
    assert c.timeout == 5 and c.defaults["get"].mutating is False and c._portal is None


def test_metadata_precedence():
    r = Remote("pay", command=["srv"], tools={"refund": {"mutating": True, "risk": "money"}, "peek": {"mutating": False}},
               defaults=[ToolSpec("get_charge", "", {}, mutating=False), ToolSpec("charge", "", {}, mutating=True, risk="money")])

    def spec(name, annotations=None, **extra):
        return r._spec({"name": name, "description": "d", "inputSchema": {"type": "object"},
                        **({"annotations": annotations} if annotations else {}), **extra})

    assert spec("refund", {"readOnlyHint": True}).mutating is True  # config override wins
    assert spec("refund").risk == "money"
    assert spec("peek", {"destructiveHint": True}).mutating is False
    assert spec("peek", {"destructiveHint": True}).risk is None  # not mutating, so not destructive
    assert spec("get_charge").mutating is False  # from the virtual component
    assert spec("charge", {"readOnlyHint": True}).risk == "money"
    assert spec("unannotated").mutating is True and spec("unannotated").risk is None
    assert spec("reader", {"readOnlyHint": True}).mutating is False
    assert spec("wipe", {"destructiveHint": True}).risk == "destructive"
    bare = r._spec({"name": "bare"})
    assert bare.description == "" and bare.input_schema == {"type": "object", "properties": {}}


def test_results_and_errors():
    assert _content_value({"structuredContent": {"a": 1}, "content": []}) == {"a": 1}
    assert _content_value({"content": [{"type": "text", "text": '{"a": 1}'}]}) == {"a": 1}
    assert _content_value({"content": [{"type": "text", "text": "plain"}]}) == "plain"
    assert _content_value({"content": []}) is None
    two = _content_value({"content": [{"type": "text", "text": "1"}, {"type": "image", "data": "x"}]})
    assert two == [1, {"type": "image", "data": "x"}]

    e = _error_from({"content": [{"type": "text", "text": '{"error": "charge_not_found", "message": "No charge", '
                                                           '"details": {"id": "x"}}'}]})
    assert (e.code, e.message, e.details) == ("charge_not_found", "No charge", {"id": "x"})
    e = _error_from({"content": [{"type": "text", "text": "boom"}]})
    assert (e.code, e.message) == ("remote_error", "boom")
    e = _error_from({"content": [{"type": "text", "text": "[1]"}]})
    assert e.message == "[1]"
    assert _error_from({"content": []}).message == "null"


def test_state_semantics_without_a_server():
    r = Remote("pay", command=["srv"], mode="sandbox")
    assert r.snapshot() == "pay-remote-s1" and r.snapshot() == "pay-remote-s2"
    assert r.dump() == {} and r.tools() == [] and r.tool_names() == []
    assert r.view().kind == "table" and r.view().options == {"mode": "sandbox", "remote": "srv"}
    assert Remote("crm", url="http://h/mcp").view().options["remote"] == "http://h/mcp"
    assert r.describe() == ["sandbox MCP server with 0 tools"] and "mode=sandbox" in repr(r)
    assert r.summary == "sandbox MCP server"
    with pytest.raises(RuntimeError, match="isn't running"):
        r.call("anything")
    r.stop()  # never started: nothing to do
    r.teardown()
    with pytest.warns(RemoteStateWarning):
        r.restore("pay-remote-s1")  # no run attached: just the warning


def test_restore_inside_a_run_warns_and_logs():
    run = Env.builder("x").with_(Payments()).build().run()
    r = Remote("pay", command=["srv"], mode="real")
    r._ctx = run
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        r.restore("pay-remote-s1")
    assert any(issubclass(x.category, RemoteStateWarning) for x in w)
    assert run.log[-1].op == "state_not_restored" and "real mode" in run.log[-1].error



# -- tool names, reset hooks ------------------------------------------------------
def test_exposed_names_strip_prefix_and_rename():
    r = Remote("slack", command=["srv"], strip_prefix="slack_", rename={"slack_chat_postMessage": "post_message"})
    assert r.exposed_name("slack_list_channels") == "list_channels"
    assert r.exposed_name("slack_chat_postMessage") == "post_message"  # rename wins
    assert r.exposed_name("search") == "search"  # no prefix: kept
    assert r.exposed_name("slack_") == "slack_"  # nothing left after the prefix: kept
    assert Remote("x", command=["srv"]).exposed_name("slack_a") == "slack_a"


def test_metadata_matches_exposed_or_server_name():
    r = Remote("pay", command=["srv"], strip_prefix="pay_",
               tools={"refund": {"risk": "money"}, "pay_void": {"mutating": False}},
               defaults=[ToolSpec("get_charge", "", {}, mutating=False)])
    assert r._spec({"name": "pay_refund"}).name == "refund" and r._spec({"name": "pay_refund"}).risk == "money"
    assert r._spec({"name": "pay_void"}).mutating is False  # override keyed by the server's name
    assert r._spec({"name": "pay_get_charge"}).mutating is False  # default keyed by the exposed name


def test_reset_hook_checks():
    with pytest.raises(ValueError, match="real mode"):
        Remote("x", command=["srv"], mode="real", reset=lambda c: None)
    with pytest.raises(ValueError, match="tool: <name>"):
        Remote("x", command=["srv"], reset=[{"args": {}}])
    with pytest.raises(ValueError, match="tool: <name>"):
        Remote("x", command=["srv"], reset=[{"tool": "t", "args": [1]}])
    r = Remote("x", command=["srv"], strip_prefix="x_", rename={"a": "b"}, reset=[{"tool": "wipe"}])
    c = copy.deepcopy(r)
    assert (c.strip_prefix, c.rename, c.reset_hook) == ("x_", {"a": "b"}, [{"tool": "wipe"}])


def test_reset_hook_function_runs_on_restore():
    run = Env.builder("x").with_(Payments()).build().run()
    calls = []
    r = Remote("crm", command=["srv"], mode="sandbox", reset=lambda comp: calls.append(comp.name))
    r._ctx = run
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no RemoteStateWarning
        r.restore("crm-remote-s1")
    assert calls == ["crm"] and run.log[-1].op == "state_reset" and run.log[-1].error is None
    r._ctx = None
    r.restore("crm-remote-s1")  # no run attached: still runs, nothing to log
    assert calls == ["crm", "crm"]


def test_failing_reset_hook_warns_and_logs():
    run = Env.builder("x").with_(Payments()).build().run()

    def boom(comp):
        raise RuntimeError("sandbox said no")

    r = Remote("crm", command=["srv"], mode="sandbox", reset=boom)
    r._ctx = run
    with pytest.warns(RemoteStateWarning, match="reset hook failed.*sandbox said no"):
        r.restore("s1")
    assert run.log[-1].op == "state_not_restored" and "reset hook failed" in run.log[-1].error
