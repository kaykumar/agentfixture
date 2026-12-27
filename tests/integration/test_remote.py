"""Remote: proxy a real MCP server (an agentfixture server in a subprocess), from code and from profiles.

Every server here runs locally and offline; no vendor service is contacted and no real credentials are used.
"""

import json
import sys
import textwrap
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")

from agentfixture import Env, ToolError  # noqa: E402
from agentfixture.components import Payments  # noqa: E402
from agentfixture.guard import ProductionCredentialsError  # noqa: E402
from agentfixture.policy import Policy  # noqa: E402
from agentfixture.remote import Remote, RemoteError, RemoteStateWarning  # noqa: E402

DEMO = [sys.executable, "-c", "from agentfixture.cli import main; main(['mcp','demo'])"]
CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]

# A stand-in "vendor" MCP server: the payments tools without the component prefix, with MCP annotations,
# like a vendor's own server. It refuses to start without VENDOR_KEY, to prove the env reaches it.
VENDOR = textwrap.dedent('''
    import os, sys
    if not os.environ.get("VENDOR_KEY"):
        sys.exit("VENDOR_KEY missing")
    import mcp.types as types
    import agentfixture.mcp_server as m
    from agentfixture import Env
    from agentfixture.components import Payments

    env = Env.builder("vendor").with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}])).build()

    def tool_list(run):
        out = []
        for t in run.tools(format="raw", include_world_tools=False):
            name = t["name"][len("payments_"):]
            ro = name.startswith(("get_", "list_"))
            ann = types.ToolAnnotations(readOnlyHint=ro, destructiveHint=True if not ro else None)
            out.append(types.Tool(name=name, description=t["description"], inputSchema=t["input_schema"], annotations=ann))
        return out

    orig = m._result
    m._tool_list = tool_list
    m._result = lambda run, name, args: orig(run, "payments_" + name, args)
    m.serve(env)
''')


@pytest.fixture
def vendor(tmp_path):
    path = tmp_path / "vendor_server.py"
    path.write_text(VENDOR)
    return [sys.executable, str(path)]


def test_proxy_the_demo_server():
    r = Remote("acme", command=DEMO, mode="sandbox", tools={"payments_get_charge": {"mutating": False}},
               hide=["world_*"])
    env = Env.builder("proxy").with_(r).build()
    with env.run() as run:
        names = {t["name"] for t in run.tools()}
        assert {"acme_payments_get_charge", "acme_teams_post_message", "world_wait"} <= names
        assert "acme_world_wait" not in names  # hidden
        live = run.components["acme"]
        spec = {t.name: t for t in live.tools()}
        assert spec["payments_get_charge"].mutating is False and spec["payments_create_refund"].mutating is True
        # descriptions and schemas come through verbatim
        assert spec["payments_create_refund"].description.startswith("Refund part or all of a charge")
        assert spec["payments_create_refund"].input_schema["required"] == ["charge_id", "amount"]

        assert run.call("acme_payments_get_charge", {"charge_id": "ch_77"})["amount"] == "900.00"
        with pytest.raises(ToolError) as e:
            run.call("acme_payments_get_charge", {"charge_id": "nope"})
        assert e.value.code == "charge_not_found"  # the remote's own error code
        res = run.handle("acme_payments_create_refund", {"charge_id": "ch_77", "amount": 25})
        assert not res.is_error and json.loads(res.content)["amount"] == "25"
        with pytest.raises(ToolError) as e:
            live.call("nope")
        assert e.value.code == "unknown_tool"

        log = [a for a in run.log if a.component == "acme"]
        assert [a.op for a in log] == ["payments_get_charge", "payments_get_charge", "payments_create_refund", "nope"]
        assert log[2].mutating and not log[0].mutating and log[1].error.startswith("charge_not_found")
        assert "Components: acme (sandbox)" in str(run.report())

        with pytest.warns(RemoteStateWarning, match="can't restore its state"):
            run.reset()  # the remote keeps its refund; only the warning says so (reset clears the log)
        assert run.call("acme_payments_get_charge", {"charge_id": "ch_77"})["amount_refunded"] == "25"
    assert live._portal is None  # stopped with the run
    live.stop()  # idempotent


def test_vendor_server_through_profiles(vendor, monkeypatch):
    monkeypatch.setenv("VENDOR_TEST_KEY", "sk_test_" + "x" * 20)
    monkeypatch.setenv("VENDOR_LIVE_KEY", "sk_live_" + "y" * 24)  # looks like production
    remote = {"command": vendor, "env": {"VENDOR_KEY": "${VENDOR_TEST_KEY}"}}
    cfg = {
        "components": {"payments": {"component": "payments", "options": {"charges": CHARGES}, "sandbox": remote,
                                    "real": {**remote, "env": {"VENDOR_KEY": "${VENDOR_LIVE_KEY}"}}}},
        "credentials": "error",
        "profiles": {
            "test": {"default": "sim"},
            "staging": {"default": "sandbox", "credentials": {"mode": "error", "allow": ["VENDOR_LIVE_KEY"]}},
            "prod": {"default": "real", "policy": {"require_approval": [{"risk": "money", "over": 100}],
                                                   "rate_limit": [{"tool": "payments_get_*", "per_minute": 2}]}},
        },
    }
    # sim keeps the tripwire: the production-looking key in the environment stops the run
    with pytest.raises(ProductionCredentialsError):
        Env.from_config(cfg, "test").run().start()
    monkeypatch.delenv("VENDOR_LIVE_KEY")
    with Env.from_config(cfg, "test").run() as run:
        sim_tools = {t["name"] for t in run.tools()}

    with Env.from_config(cfg, "staging").run() as run:
        assert {t["name"] for t in run.tools()} == sim_tools  # same names in sim and sandbox
        assert run.components["payments"].mode == "sandbox"
        assert run.call("payments_get_charge", {"charge_id": "ch_1"})["id"] == "ch_1"

    # real mode: the component's own variable is allowed past the tripwire (and nothing else is)
    monkeypatch.setenv("VENDOR_LIVE_KEY", "sk_live_" + "y" * 24)
    env = Env.from_config(cfg, "prod")
    with env.run() as run:
        live = run.components["payments"]
        specs = {t.name: t for t in live.tools()}
        assert specs["create_refund"].risk == "money"  # from the virtual component, by name
        assert specs["get_charge"].mutating is False
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 40})
        with pytest.raises(ToolError) as e:
            run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 400})
        assert e.value.code == "blocked_by_policy"
        run.call("payments_get_charge", {"charge_id": "ch_1"})
        run.call("payments_get_charge", {"charge_id": "ch_1"})
        with pytest.raises(ToolError, match="rate limit"):  # wall clock in real mode
            run.call("payments_get_charge", {"charge_id": "ch_1"})
        assert run.findings and all(f["kind"] == "policy_blocked" for f in run.findings)
        servers = run.mcp_servers(target="pkg.envs:support", proxy=True)
        assert servers[0]["mode"] == "real"


def test_agentfixture_mcp_serves_a_config_file(tmp_path):
    p = tmp_path / "agentfixture.json"
    p.write_text(json.dumps({"components": {"payments": {"options": {"charges": CHARGES}}, "bank": None}}))
    cmd = [sys.executable, "-m", "agentfixture.cli", "mcp", "--config", str(p), "--profile", "test", "--only", "payments"]
    # deny_egress() guards this process's sockets; the stdio server and its pipes are unaffected
    with Env.builder("x").with_(Remote("af", command=cmd)).deny_egress().build().run() as run:
        names = {t["name"] for t in run.tools(include_world_tools=False)}
        assert "af_payments_get_charge" in names and not any(n.startswith("af_bank_") for n in names)
        assert run.call("af_payments_get_charge", {"charge_id": "ch_1"})["amount"] == "900.00"


def test_a_server_that_wont_start():
    bad = Remote("bad", command=[sys.executable, "-c", "import sys; sys.exit(3)"], timeout=10)
    with pytest.raises(RemoteError, match="Couldn't start the MCP server for component 'bad'"):
        Env.builder("x").with_(bad).build().run().start()


def test_missing_variable_is_named_not_leaked(monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    r = Remote("pay", command=DEMO, env={"K": "${NOT_SET_ANYWHERE}"})
    with pytest.raises(RemoteError, match="NOT_SET_ANYWHERE is not set"):
        Env.builder("x").with_(r).build().run().start()


def test_transport_failure_during_a_call(monkeypatch):
    with Env.builder("x").with_(Remote("acme", command=DEMO)).build().run() as run:
        live = run.components["acme"]

        async def broken(tool, args):
            raise ConnectionError("pipe closed")

        monkeypatch.setattr(live, "_call", broken)
        with pytest.raises(ToolError) as e:
            run.call("acme_payments_get_charge", {"charge_id": "ch_77"})
        assert e.value.code == "remote_unavailable" and "pipe closed" in e.value.message
        assert run.log[-1].error.startswith("remote_unavailable")


def test_stop_warns_if_the_session_ended_badly():
    run = Env.builder("x").with_(Remote("acme", command=DEMO)).build().run()
    run.start()
    live = run.components["acme"]

    class Boom:
        def result(self, timeout=None):
            raise RuntimeError("ended badly")

    real_main, live._main = live._main, Boom()
    with pytest.warns(UserWarning, match="didn't close cleanly"):
        run.stop()
    real_main.result(timeout=10)  # the real session still closed


# -- streamable HTTP, with an in-memory stand-in for the network -------------------------
def _in_memory_http(monkeypatch, seen):
    """Replace the HTTP transport with memory streams wired to an in-process agentfixture MCP server."""
    from mcp.client import streamable_http as sh

    from agentfixture.mcp_server import build_server

    inner = Env.builder("vendor").with_(Payments(charges=CHARGES)).build().run()
    inner.start()

    @asynccontextmanager
    async def fake_http_client(headers=None, **kw):
        seen["headers"] = headers
        yield object()

    @asynccontextmanager
    async def fake_transport(url, *, http_client=None, **kw):
        seen["url"] = url
        c2s_send, c2s_recv = anyio.create_memory_object_stream(100)
        s2c_send, s2c_recv = anyio.create_memory_object_stream(100)
        server = build_server(inner)
        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: server.run(c2s_recv, s2c_send, server.create_initialization_options()))
            yield s2c_recv, c2s_send, (lambda: None)
            tg.cancel_scope.cancel()

    monkeypatch.setattr(sh, "create_mcp_http_client", fake_http_client)
    monkeypatch.setattr(sh, "streamable_http_client", fake_transport)
    return inner


def test_http_remote(monkeypatch):
    seen = {}
    inner = _in_memory_http(monkeypatch, seen)
    monkeypatch.setenv("CRM_TOKEN", "tok_123")
    r = Remote("crm", url="https://crm.example.test/mcp", headers={"Authorization": "Bearer ${CRM_TOKEN}"}, mode="real",
               tools={"payments_get_charge": {"mutating": False}})
    env = Env.builder("x").with_(r).policy(Policy().read_only("crm")).build()
    with env.run() as run:
        assert seen == {"headers": {"Authorization": "Bearer tok_123"}, "url": "https://crm.example.test/mcp"}
        assert run.call("crm_payments_get_charge", {"charge_id": "ch_1"})["id"] == "ch_1"
        with pytest.raises(ToolError) as e:  # unannotated tools count as mutating, so read-only blocks them
            run.call("crm_payments_create_refund", {"charge_id": "ch_1", "amount": 1})
        assert e.value.code == "blocked_by_policy"
        with pytest.raises(ValueError, match="proxy=False connects straight"):
            run.mcp_servers()  # real mode + a policy: routed through agentfixture by default
        with pytest.warns(UserWarning, match="bypass the policy"):
            (entry,) = run.mcp_servers(proxy=False)
        assert entry["type"] == "http" and entry["mode"] == "real"
        (proxied,) = run.mcp_servers(target="mymod:env")
        assert proxied["name"] == "agentfixture" and proxied["components"] == ["crm"]
    inner.stop()


def test_pagination():
    from agentfixture.remote import _list_all_tools

    class Page:
        def __init__(self, tools, cursor):
            self.tools, self.nextCursor = tools, cursor

    class Session:
        def __init__(self):
            self.calls = []

        async def list_tools(self, params=None):
            self.calls.append(getattr(params, "cursor", None))
            return {None: Page(["a"], "c1"), "c1": Page(["b"], "c2"), "c2": Page(["c"], "c2")}[self.calls[-1]]

    s = Session()
    assert anyio.run(_list_all_tools, s) == ["a", "b", "c"]
    assert s.calls == [None, "c1", "c2"]


def test_strip_prefix_gives_the_virtual_names():
    r = Remote("payments", command=DEMO, mode="sandbox", strip_prefix="payments_",
               rename={"teams_post_message": "post_to_teams"}, hide=["world_*", "email_*", "db_*", "bank_*", "teams_*"])
    with Env.builder("x").with_(r).build().run() as run:
        names = {t["name"] for t in run.tools(include_world_tools=False)}
        assert "payments_get_charge" in names and "payments_create_refund" in names
        assert not any(n.startswith("payments_payments_") for n in names)
        assert "payments_post_to_teams" not in names  # hidden by the server's own name (teams_*)
        assert run.call("payments_get_charge", {"charge_id": "ch_77"})["amount"] == "900.00"  # forwarded under the server's name
        assert run.log[-1].component == "payments" and run.log[-1].op == "get_charge"


def test_two_tools_with_the_same_exposed_name_are_refused():
    r = Remote("p", command=DEMO, rename={"payments_get_charge": "get", "payments_list_charges": "get"})
    with pytest.raises(RemoteError, match="would both be called 'get'"):
        Env.builder("x").with_(r).build().run().start()


def test_sandbox_reset_steps_run_on_run_reset():
    r = Remote("acme", command=DEMO, mode="sandbox", strip_prefix="payments_", hide=["world_*"],
               reset=[{"tool": "teams_list_channels"}])
    with Env.builder("x").with_(r).build().run() as run:
        run.call("acme_create_refund", {"charge_id": "ch_77", "amount": 5})
        run.reset()
        ops = [(a.actor, a.op) for a in run.log]
        assert ("system", "teams_list_channels") in ops and ("system", "state_reset") in ops
        assert ("agent", "create_refund") not in ops  # the old trial's log is gone, the cleanup is kept


def test_egress_guard_warns_about_stdio_servers():
    r = Remote("acme", command=DEMO, mode="sandbox")
    with pytest.warns(UserWarning, match="egress guard covers this Python process only.*acme"):
        with Env.builder("x").with_(r).deny_egress().build().run():
            pass


def test_same_tool_names_in_sim_and_real_with_a_flavour(tmp_path):
    """The Teams flavour in sim mode and a prefixed "vendor" server in real mode expose identical tools."""
    # The stand-in vendor serves the flavour as component "teams", so its tools are teams_list_joined_teams etc.,
    # the prefixed names a vendor's server would use.
    (tmp_path / "vendor_teams.py").write_text(textwrap.dedent('''
        from agentfixture import Env
        from agentfixture.flavours.teams import teams_compatible
        env = Env.builder("vendor").with_(teams_compatible({"Support": ["general"]})).build()
    '''))
    cfg = {
        "components": {"teams": {
            "component": "agentfixture.flavours.teams:teams_compatible",
            "options": {"teams": {"Support": ["general"]}},
            "real": {"command": [sys.executable, "-m", "agentfixture.cli", "mcp", "vendor_teams:env"],
                     "cwd": str(tmp_path), "strip_prefix": "teams_", "hide": ["world_*"]},
        }},
        "profiles": {"test": {"default": "sim"}, "prod": {"default": "real"}},
    }
    with Env.from_config(cfg, "test").run() as sim:
        sim_tools = {t["name"]: t["input_schema"] for t in sim.tools(include_world_tools=False)}
    with Env.from_config(cfg, "prod").run() as real:
        real_tools = {t["name"]: t["input_schema"] for t in real.tools(include_world_tools=False)}
        assert real.report().modes == {"teams": "real"}
        sent = real.call("teams_send_channel_message", {"team_id": "Support", "channel_id": "general", "content": "hi"})
        assert sent["body"] == {"contentType": "text", "content": "hi"}  # the vendor's (Graph-style) result
        assert real.components["teams"].tools()[0].name == "list_joined_teams"
    assert sim_tools == real_tools and "teams_send_channel_message" in sim_tools
