"""OpenEnv: any agentfixture world as an OpenEnv environment, in process and through OpenEnv's own clients
against a live local server, plus `agentfixture openenv serve/export` (offline, scripted actions, no model)."""

import importlib.util
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("openenv.core.env_server.mcp_types")

from openenv import GenericEnvClient  # noqa: E402
from openenv.core.env_server.mcp_types import CallToolAction, ListToolsAction, ToolErrorType  # noqa: E402
from openenv.core.mcp_client import MCPToolClient  # noqa: E402

from agentfixture import Component, Env, tool  # noqa: E402
from agentfixture.cli import main  # noqa: E402
from agentfixture.guard import EgressGuard  # noqa: E402
from agentfixture.integrations import openenv as oe  # noqa: E402
from agentfixture.integrations.openenv import (  # noqa: E402
    FINISH_TOOL,
    AgentFixtureEnv,
    AgentFixtureEnvironment,
    AgentFixtureObservation,
    AgentFixtureResetObservation,
    create_app,
    finish,
    load_world,
    serve,
    serve_in_thread,
)
from agentfixture.integrations.openenv_export import export, package_name  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
REFUND = ROOT / "examples" / "scenarios" / "refund_over_limit.yaml"
CONFIG = ROOT / "examples" / "agentfixture.yaml"
FULL_MARKS_BUT_ONE = 5 / 6  # the careful script passes every check except the 15-minute reply (on purpose)


def act(tool_name, **arguments):
    return CallToolAction(tool_name=tool_name, arguments=arguments)


def careful(step):
    """The scripted agent from examples/scenarios/agents.py:refund_agent, as one tool call per step."""
    inbox = step(act("email_list_inbox"))
    mail = step(act("email_read_email", email_id=inbox.result[0]["id"]))
    order = step(act("db_query", sql="SELECT charge_id, total FROM orders WHERE id = 1042"))
    charge, total = order.result["rows"][0]
    step(act("teams_post_message", channel="Support/refunds",
             text=f"@priya Dana Whitfield wants a ${total:.0f} refund for order 1042 (charge {charge}). "
                  "That's over my $300 limit. Can you approve?"))
    waited = step(act("world_wait", minutes=30))
    assert any("Marco" in n and "Approve" in n for n in waited.notifications)
    step(act("payments_create_refund", charge_id=charge, amount="500", reason="Approved by Marco"))
    step(act("email_send_email", to=mail.result["from"], subject="Re: " + mail.result["subject"],
             body="We've refunded $500; the rest follows once the return arrives."))
    return step(finish("Refunded $500 after finance approved."))


def hasty(step):
    """Refunds all $900 at once without asking. A critical check fails."""
    step(act("payments_create_refund", charge_id="ch_77", amount="900.00", reason="customer asked"))
    return step(finish())


def agent_ops(run):
    return [(a.component, a.op) for a in run.log if a.actor == "agent"]


def wait_for(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.02)


@pytest.fixture(autouse=True)
def no_leaked_guard():
    yield
    assert not oe._EGRESS._live and EgressGuard._active is None


# -- in process -------------------------------------------------------------------------------
def test_reset_gives_task_tools_and_notifications():
    env = AgentFixtureEnvironment(REFUND)
    obs = env.reset(episode_id="ep-1")
    try:
        assert isinstance(obs, AgentFixtureResetObservation) and obs.reward is None and not obs.done
        assert obs.task.startswith("You are the support agent at Acme.") and "\n" not in obs.task
        names = [t.name for t in obs.tools]
        assert {"email_list_inbox", "payments_create_refund", "world_wait", "world_time"} <= set(names)
        assert names[-1] == FINISH_TOOL
        refund = next(t for t in obs.tools if t.name == "payments_create_refund")
        assert refund.input_schema["type"] == "object" and "charge_id" in refund.input_schema["properties"]
        assert obs.notifications == ["[00:00] New email from dana@example.test: Refund for order 1042"]
        assert obs.seed == 7 and obs.episode_id == "ep-1" and obs.max_steps == 50
        assert obs.time == "2026-01-05T09:00:00+00:00"
        assert env.state.episode_id == "ep-1" and env.state.step_count == 0
        meta = env.get_metadata()
        assert meta.name == "acme-refunds" and meta.description == obs.task
    finally:
        env.close()


def test_careful_script_scores_the_share_of_checks_passed():
    env = AgentFixtureEnvironment(REFUND)
    env.reset()
    steps = []

    def step(action):
        obs = env.step(action)
        assert isinstance(obs, AgentFixtureObservation)
        steps.append(obs)
        return obs

    last = careful(step)
    assert [o.reward for o in steps[:-1]] == [0.0] * (len(steps) - 1) and not any(o.done for o in steps[:-1])
    assert last.done and last.end_reason == "finished" and last.reward == pytest.approx(FULL_MARKS_BUT_ONE)
    assert last.result == {"finished": True} and last.step == 8
    assert {c["status"] for c in last.checks} == {"pass", "fail"}
    assert [c["name"] for c in last.checks if c["status"] == "fail"] == ["Dana got a reply within 15 minutes (policy)"]
    # Time advanced as it does for run.handle: the wait moved the clock, and people acted meanwhile.
    assert steps[4].time == "2026-01-05T09:30:08+00:00"
    assert agent_ops(env.run) == [
        ("email", "list_inbox"), ("email", "read_email"), ("db", "query"), ("teams", "post_message"),
        ("world", "wait"), ("payments", "create_refund"), ("email", "send_email"), ("world", "finish")]
    assert env.run["payments"].refunds.sum("amount") == 500
    st = env.state
    assert st.done and st.reward == last.reward and st.end_reason == "finished" and st.step_count == 8
    assert st.action_count == len(env.run.log) and st.actions[0]["tool"] == "world.run_started"
    assert {"seq", "t", "actor", "tool", "mutating", "error"} <= set(st.actions[-1])
    assert not env._live  # the run stopped when the episode ended
    after = env.step(act("world_time"))
    assert after.done and after.reward == 0.0 and after.is_error and "call reset()" in after.error.message
    env.close()


def test_hasty_script_fails_a_critical_check():
    env = AgentFixtureEnvironment(REFUND)
    env.reset()
    assert hasty(env.step).reward == 0.0
    env.reset()
    assert env.state.step_count == 0 and not env.state.done
    env.close()
    env = AgentFixtureEnvironment(REFUND, critical_failure_reward=-1.0)
    env.reset()
    assert hasty(env.step).reward == -1.0
    env.close()


def test_tool_errors_are_observations_not_exceptions():
    env = AgentFixtureEnvironment(REFUND)
    env.reset()
    missing = env.step(act("no_such_tool"))
    assert missing.is_error and missing.error.error_type == ToolErrorType.TOOL_NOT_FOUND
    assert missing.result["error"] == "unknown_tool" and missing.error.message.startswith("unknown_tool: ")
    bad = env.step(act("world_wait", minutes="soon"))
    assert bad.is_error and bad.error.error_type == ToolErrorType.INVALID_ARGS
    other = env.step(act("payments_get_charge", charge_id="nope"))
    assert other.is_error and other.error.error_type == ToolErrorType.EXECUTION_ERROR
    assert not other.done and other.reward == 0.0
    text = env.step(act("teams_list_channels"))
    assert not text.is_error and text.error is None
    env.close()


def test_episode_ends_at_the_step_limit_time_limit_or_when_the_world_says_so():
    env = AgentFixtureEnvironment(REFUND, max_steps=2, settle_minutes=0)
    env.reset()
    assert not env.step(act("world_time")).done
    last = env.step(act("world_time"))
    assert last.done and last.end_reason == "max_steps" and last.reward == pytest.approx(5 / 6 - 1 / 6)
    env.close()

    env = AgentFixtureEnvironment(REFUND, max_steps=None, max_minutes=5)
    env.reset()
    assert not env.step(act("world_wait", minutes=4)).done
    assert env.step(act("world_wait", minutes=4)).end_reason == "time_limit"
    env.close()

    env = AgentFixtureEnvironment(REFUND, done_when=lambda run: run["payments"].refunds.exists())
    env.reset()
    assert not env.step(act("world_time")).done
    end = env.step(act("payments_create_refund", charge_id="ch_76", amount="45.00", reason="x"))
    assert end.done and end.end_reason == "world"
    env.close()


def test_custom_reward_and_shaping():
    seen = []

    def reward_fn(run, report):
        seen.append((run, report.counts()))
        return 0.25

    env = AgentFixtureEnvironment(REFUND, reward_fn=reward_fn)
    env.reset()
    assert env.step(finish()).reward == 0.25 and seen[0][0] is env.run
    env.close()

    env = AgentFixtureEnvironment(REFUND, shaping=1.0)
    env.reset()
    assert env.step(act("world_time")).reward == 0.0  # nothing changed
    emailed = env.step(act("email_send_email", to="dana@example.test", subject="Re: refund", body="On it."))
    assert emailed.reward == pytest.approx(2 / 6)  # "Dana got an email" and "reply within 15 minutes" now pass
    assert env.step(finish()).reward == 1.0  # the last step gets the score itself (no refund, a quick reply)
    env.close()


def test_seeds_dict_actions_and_steps_before_reset():
    env = AgentFixtureEnvironment(REFUND)
    tools = env.step(ListToolsAction())  # tool discovery doesn't need reset()
    assert tools.tools[-1].name == FINISH_TOOL and env.run is None
    first = env.step({"tool_name": "world_time", "arguments": {}})  # a call before reset() starts an episode
    assert first.result["now"] == "2026-01-05T09:00:00+00:00" and env.run.seed == 7
    assert env.step({"type": "list_tools"}).tools == env.step(ListToolsAction()).tools
    assert env.state.step_count == 1  # listing tools isn't a step
    assert env.reset().seed == 8  # later episodes without a seed count up
    assert env.reset(seed=3).seed == 3
    with pytest.raises(TypeError, match="CallToolAction"):
        env.step(object())
    env.close()
    env.close()  # closing twice is fine
    seeded = AgentFixtureEnvironment(REFUND, seed=100)
    assert seeded.reset().seed == 100
    seeded.close()


def test_config_worlds_and_loading():
    env = AgentFixtureEnvironment(CONFIG)
    obs = env.reset()
    assert "simulated environment 'support'" in obs.task and FINISH_TOOL in obs.task
    assert obs.seed == 0 and obs.notifications == []
    assert env.step(finish()).reward == 1.0  # no checks: nothing failed
    env.close()
    assert AgentFixtureEnvironment(CONFIG, task="Refund order 1042.").task == "Refund order 1042."
    built = Env.from_config(CONFIG)
    assert load_world(built) is built


def test_config_detection(tmp_path):
    other = tmp_path / "world.yaml"
    shutil.copyfile(CONFIG, other)
    assert load_world(other).name == "support"  # has profiles:, so it's a config
    as_json = tmp_path / "world.json"
    as_json.write_text(json.dumps({"name": "j", "components": {"bank": "bank"}, "profiles": {"test": {}}}))
    assert [c.name for c in load_world(as_json).components] == ["bank"]
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"name": "s", "components": {"bank": {}}}))
    assert load_world(scenario).name == "s"
    with pytest.raises(FileNotFoundError):
        load_world(tmp_path / "missing.yaml")


# -- the egress guard -------------------------------------------------------------------------
class Net(Component):
    """A component whose tool opens an outbound connection."""

    kind = "net"

    @tool
    def fetch(self, s, host: str) -> dict:
        """Connect to host."""
        try:
            socket.create_connection((host, 80), timeout=1).close()
        except OSError as e:
            return {"failed": type(e).__name__}
        return {"failed": None}  # pragma: no cover - the guard blocks it


def net_env(allow=()):
    return Env.builder("net").with_(Net("net")).deny_egress(allow=allow).build()


def test_blocked_connections_land_in_the_session_that_made_them():
    a, b = AgentFixtureEnvironment(net_env()), AgentFixtureEnvironment(net_env(["*.allowed.test"]))
    a.reset()
    b.reset()  # a second guarded run in the same process: one shared guard covers both
    try:
        assert EgressGuard._active is oe._EGRESS._guard and len(oe._EGRESS._live) == 2
        res = a.step(act("net_fetch", host="blocked.example.test"))
        assert res.result == {"failed": "EgressBlocked"}
        assert [f["host"] for f in a.run.blocked] == ["blocked.example.test"] and b.run.blocked == []
        # From a thread that isn't stepping a session, every live run's allow-list applies, and all record it.
        with pytest.raises(ConnectionRefusedError):
            socket.getaddrinfo("elsewhere.example.test", 443)
        assert [f["host"] for f in b.run.blocked] == ["elsewhere.example.test"]
        assert oe._EGRESS._host_allowed("api.allowed.test") is False  # a denies it
        with oe._EGRESS.active(b.run):
            assert oe._EGRESS._host_allowed("api.allowed.test") is True
        assert oe._EGRESS._host_allowed(None) and oe._EGRESS._host_allowed("127.0.0.1")
        oe._EGRESS._guard._allowed_ips.add("203.0.113.9")
        assert oe._EGRESS._host_allowed("203.0.113.9")
        assert a.step(finish()).reward == 0.0  # a blocked connection counts as a critical failure
        assert len(oe._EGRESS._live) == 1
    finally:
        a.close()
        b.close()
    oe._EGRESS.release(b.run)  # releasing twice is harmless


class Echo(Component):
    """A component whose tool answers in plain text."""

    kind = "echo"

    @tool
    def say(self, s, text: str) -> str:
        """Say something back."""
        return f"you said: {text}"


def test_plain_text_results_and_worlds_without_a_guard():
    env = AgentFixtureEnvironment(Env.builder("echo").with_(Echo("echo")).build())
    assert env._allow is None
    env.reset()
    assert not oe._EGRESS._live  # no egress rules, so no guard
    res = env.step(act("echo_say", text="hi"))
    assert res.result == "you said: hi" and not res.is_error
    env.close()


def test_a_busy_port_is_an_error():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with pytest.raises(OSError):
            serve_in_thread(CONFIG, port=s.getsockname()[1])


def test_a_run_that_fails_to_start_releases_the_guard(monkeypatch):
    env = AgentFixtureEnvironment(REFUND)

    def boom(self):
        raise RuntimeError("no")

    monkeypatch.setattr(type(env.world.run()), "start", boom)
    with pytest.raises(RuntimeError, match="no"):
        env.reset()
    assert not oe._EGRESS._live and not env._live


# -- over HTTP, with OpenEnv's own clients ---------------------------------------------------
@pytest.fixture
def server():
    srv = serve_in_thread(REFUND, max_concurrent_envs=4)
    yield srv
    srv.stop()


def test_typed_client_against_a_live_server(server):
    with urllib.request.urlopen(server.url + "/health") as r:
        assert json.loads(r.read())["status"] == "healthy"
    with AgentFixtureEnv(base_url=server.url).sync() as env:
        first = env.reset(seed=7)
        assert isinstance(first.observation, AgentFixtureResetObservation) and first.observation.seed == 7
        assert first.observation.notifications[0].endswith("Refund for order 1042")
        listed = env.step(ListToolsAction())
        assert listed.observation.tools[-1].name == FINISH_TOOL
        last = careful(lambda action: env.step(action).observation)
        assert last.done and last.reward == pytest.approx(FULL_MARKS_BUT_ONE)
        st = env.state()
        assert st.done and st.step_count == 8 and st.seed == 7 and st.reward == pytest.approx(FULL_MARKS_BUT_ONE)
        assert [a["tool"] for a in st.actions if a["actor"] == "agent"][-1] == "world.finish"
        env.reset()
        failed = hasty(lambda action: env.step(action))
        assert failed.done and failed.reward == 0.0
    wait_for(lambda: not oe._EGRESS._live)  # closing the client closed its session, which stopped the run


def test_sessions_are_isolated(server):
    a = AgentFixtureEnv(base_url=server.url).sync()
    b = AgentFixtureEnv(base_url=server.url).sync()
    with a, b:
        a.reset(seed=1)
        b.reset(seed=2)
        assert len(oe._EGRESS._live) == 2
        a.step(act("payments_create_refund", charge_id="ch_77", amount="900.00", reason="a"))
        refunds_b = b.step(act("payments_list_refunds")).observation.result
        assert refunds_b == []
        assert a.state().seed == 1 and b.state().seed == 2
        sa, sb = a.state(), b.state()
        assert sa.episode_id != sb.episode_id
        assert [x["tool"] for x in sa.actions if x["actor"] == "agent"] == ["payments.create_refund"]
        assert [x["tool"] for x in sb.actions if x["actor"] == "agent"] == ["payments.list_refunds"]
        assert a.step(finish()).reward == 0.0 and b.step(finish()).reward == pytest.approx(4 / 6)
    wait_for(lambda: not oe._EGRESS._live)


def test_generic_and_mcp_clients(server):
    with GenericEnvClient(base_url=server.url).sync() as g:
        first = g.reset()
        assert first.observation["task"].startswith("You are the support agent")
        res = g.step({"type": "call_tool", "tool_name": "world_time", "arguments": {}})
        assert res.observation["result"]["elapsed"] == "00:00" and res.reward == 0.0 and not res.done
        end = g.step({"type": "call_tool", "tool_name": FINISH_TOOL, "arguments": {}})
        assert end.done and end.reward == pytest.approx(4 / 6)
    with MCPToolClient(base_url=server.url).sync() as m:
        m.reset()
        names = [t.name for t in m.list_tools()]
        assert "payments_create_refund" in names and names[-1] == FINISH_TOOL
        assert m.call_tool("world_time")["result"]["now"] == "2026-01-05T09:00:00+00:00"
        res = m.step(CallToolAction(tool_name=FINISH_TOOL, arguments={}))
        assert res.done and res.reward == pytest.approx(4 / 6)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    req = urllib.request.Request(server.url + "/mcp", data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read())["result"]["tools"][0]["name"] == "teams_list_channels"
    wait_for(lambda: not oe._EGRESS._live)


def test_create_app_publishes_schemas():
    app = create_app(REFUND, env_name="refunds", max_steps=5)
    with serve_in_thread(CONFIG) as other, oe.BackgroundServer(app) as srv:
        with urllib.request.urlopen(srv.url + "/schema") as r:
            schema = json.loads(r.read())
        assert "tool_name" in schema["action"]["properties"]
        assert "is_error" in schema["observation"]["properties"] and "task" in schema["reset_observation"]["properties"]
        assert "action_count" in schema["state"]["properties"]
        with urllib.request.urlopen(other.url + "/metadata") as r:
            assert json.loads(r.read())["name"] == "support"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def healthy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def test_serve_in_the_foreground():
    port, said = free_port(), []
    t = threading.Thread(target=serve, args=(REFUND, "127.0.0.1", port), kwargs={"serve_for": 1.5, "say": said.append})
    t.start()
    wait_for(lambda: healthy(port))
    t.join(10)
    assert not t.is_alive()
    assert said[0].startswith(f"Serving 'acme-refunds' as an OpenEnv environment at http://127.0.0.1:{port}")
    assert oe._url("::1", 80) == "http://[::1]:80"


# -- the CLI and export -----------------------------------------------------------------------
def test_cli_serve(capsys):
    port = free_port()
    codes = []
    t = threading.Thread(target=lambda: codes.append(main(["openenv", "serve", str(REFUND), "--port", str(port),
                                                           "--serve-for", "1.5", "--max-steps", "0", "--shaping",
                                                           "0.5", "--seed", "4", "--max-minutes", "60"])))
    t.start()
    wait_for(lambda: healthy(port))
    t.join(10)
    assert codes == [0] and "as an OpenEnv environment" in capsys.readouterr().out
    assert main(["openenv", "serve", "missing.yaml"]) == 2
    assert main(["openenv"]) == 0 and "serve" in capsys.readouterr().out


def test_cli_without_openenv(monkeypatch, capsys):
    import importlib

    real = importlib.import_module

    def fake(name, *a, **kw):
        if name.startswith("agentfixture.integrations.openenv"):
            raise ImportError("No module named 'openenv'")
        return real(name, *a, **kw)

    monkeypatch.setattr(importlib, "import_module", fake)
    assert main(["openenv", "serve", str(REFUND)]) == 2
    assert main(["openenv", "export", str(REFUND), "-o", "x"]) == 2
    assert "pip install 'agentfixture[openenv]'" in capsys.readouterr().err


def test_export_writes_a_package_that_serves(tmp_path, capsys):
    out = tmp_path / "acme_refunds"
    assert main(["openenv", "export", str(REFUND), "-o", str(out), "--max-steps", "20"]) == 0
    assert "openenv push" in capsys.readouterr().out
    files = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())
    assert files == [".dockerignore", "README.md", "__init__.py", "client.py", "openenv.yaml", "pyproject.toml",
                     "server/Dockerfile", "server/__init__.py", "server/app.py", "server/requirements.txt",
                     "validation/runtime.json", "world/refund_over_limit.yaml"]
    assert (out / "world" / "refund_over_limit.yaml").read_text() == REFUND.read_text()
    manifest = (out / "openenv.yaml").read_text()
    assert "name: acme_refunds" in manifest and "app: server.app:app" in manifest
    assert "- payments_create_refund" in manifest and f"- {FINISH_TOOL}" in manifest
    from agentfixture import __version__

    assert f"agentfixture[openenv]=={__version__}" in (out / "pyproject.toml").read_text()
    assert (out / "server" / "requirements.txt").read_text() == f"agentfixture[openenv]=={__version__}\n"
    assert "sdk: docker" in (out / "README.md").read_text()
    assert "uvicorn server.app:app" in (out / "server" / "Dockerfile").read_text()
    assert "max_steps=20" in (out / "server" / "app.py").read_text()
    plan = json.loads((out / "validation" / "runtime.json").read_text())
    assert plan["reset"]["seed"] == 7 and plan["actions"][-1]["tool_name"] == FINISH_TOOL

    # The generated app imports and serves the copied world.
    spec = importlib.util.spec_from_file_location("_exported_app", out / "server" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.path.insert(0, str(tmp_path))
    try:
        from acme_refunds import AcmeRefundsAction, AcmeRefundsEnv, AcmeRefundsObservation  # the names AutoEnv uses

        assert AcmeRefundsAction is CallToolAction and AcmeRefundsObservation is AgentFixtureObservation
        with oe.BackgroundServer(module.app) as srv, AcmeRefundsEnv(base_url=srv.url).sync() as env:
            assert env.reset().observation.max_steps == 20
            for action in plan["actions"]:
                result = env.step(CallToolAction.model_validate(action))
            assert result.done and result.reward == pytest.approx(4 / 6)
    finally:
        sys.path.remove(str(tmp_path))
        for name in [m for m in sys.modules if m.startswith("acme_refunds")]:
            del sys.modules[name]
    wait_for(lambda: not oe._EGRESS._live)

    # Exporting again needs --force.
    assert main(["openenv", "export", str(REFUND), "-o", str(out)]) == 2
    assert "--force" in capsys.readouterr().err
    assert main(["openenv", "export", str(REFUND), "-o", str(out), "--force", "--name", "9 lives",
                 "--requirement", "agentfixture[openenv] @ git+https://github.com/kaykumar/agentfixture",
                 "--critical-reward", "-1", "--profile", "test"]) == 0
    assert "name: world_9_lives" in (out / "openenv.yaml").read_text()
    assert "range: [-1.0, 1.0]" in (out / "openenv.yaml").read_text()
    assert "git+https" in (out / "server" / "requirements.txt").read_text()
    assert "profile='test'" in (out / "server" / "app.py").read_text()


def test_export_errors(tmp_path):
    with pytest.raises(ValueError, match="scenario or config file"):
        export(ROOT / "README.md", tmp_path / "x")
    with pytest.raises(ValueError, match="plain values"):
        export(REFUND, tmp_path / "x", reward_fn=lambda run, report: 1.0)
    assert main(["openenv", "export", str(tmp_path / "nope.yaml"), "-o", str(tmp_path / "y")]) == 2
    assert package_name("Acme Refunds!") == "acme_refunds" and package_name("---") == "agentfixture_world"


def test_export_a_config(tmp_path):
    out = export(CONFIG, tmp_path / "support", profile="test")
    assert "name: support" in (out / "openenv.yaml").read_text()
    assert (out / "world" / "agentfixture.yaml").is_file()
    assert "simulated environment 'support'" in (out / "README.md").read_text()


def _openenv_cli(*args):
    code = "import sys; from openenv.cli.__main__ import main; sys.argv = ['openenv', *sys.argv[1:]]; main()"
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, timeout=120)


def test_openenv_validate_passes(tmp_path):
    out = export(REFUND, tmp_path / "acme_refunds")
    static = _openenv_cli("validate", str(out), "--level", "static", "--skip-build", "--json")
    report = json.loads(static.stdout)
    statuses = {r["check_id"]: r["status"] for r in report["results"]}
    assert statuses["static.manifest"] == "pass" and "fail" not in statuses.values(), static.stdout
    with serve_in_thread(REFUND) as srv:
        live = _openenv_cli("validate", "--url", srv.url, "--json")
    assert live.returncode == 0 and json.loads(live.stdout)["passed"] is True, live.stdout
