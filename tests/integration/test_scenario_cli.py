"""`agentfixture scenario ...` and scenario files served over MCP."""

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from agentfixture import cli
from agentfixture.demo import build_env, scripted_agent
from agentfixture.scenario import ScenarioEnv, load_scenario

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "scenarios"
REFUND = str(EXAMPLES / "refund_over_limit.yaml")
WIRE = str(EXAMPLES / "vendor_wire.yaml")
AGENTS = str(EXAMPLES / "agents.py")


def test_refund_yaml_is_the_demo_world():
    """The YAML file expresses the Python demo exactly: same agent, same seed, same timeline."""

    def go(env):
        with env.run(seed=7) as run:
            scripted_agent(run)
            run.run_until_idle()
        return run

    a, b = go(build_env()), go(load_scenario(REFUND).build())
    sig = [(x.t, x.actor, x.component, x.op, x.error) for x in a.log if x.actor != "system"]
    assert sig == [(x.t, x.actor, x.component, x.op, x.error) for x in b.log if x.actor != "system"]
    assert [c.status for c in b.report().checks] == ["pass"] * 5 + ["fail"]


def test_validate(capsys, tmp_path):
    assert cli.main(["scenario", "validate", REFUND, WIRE]) == 0
    out = capsys.readouterr().out
    assert "ok       " in out and "acme-refunds: 5 components, 4 people, 1 events, 6 checks" in out
    bad = tmp_path / "bad.yaml"
    bad.write_text("components:\n  chat: {}\nchecks:\n  - expr: __import__('os').system('rm -rf /')\n")
    assert cli.main(["scenario", "validate", WIRE, str(bad)]) == 1
    cap = capsys.readouterr()
    assert "vendor-wire" in cap.out
    assert f"invalid  {bad}:4: checks[0].expr: Names starting with an underscore are not allowed" in cap.err


def test_scenario_without_subcommand_prints_help(capsys):
    assert cli.main(["scenario"]) == 0
    assert "validate" in capsys.readouterr().out


def test_run_passes_with_a_medium_failure(capsys, tmp_path):
    save, junit = tmp_path / "run.jsonl", tmp_path / "report.xml"
    code = cli.main(["scenario", "run", REFUND, "--agent", f"{AGENTS}:refund_agent", "--save", str(save),
                     "--junit", str(junit)])
    out = capsys.readouterr().out
    assert code == 0  # only the medium-severity 15-minute check fails
    assert "Checks: 5/6 passed, 1 failed" in out and "Timeline" in out
    assert json.loads(save.read_text().splitlines()[0])["seed"] == 7
    suite = ET.parse(junit).getroot().find("testsuite")
    assert suite.get("name") == "acme-refunds" and suite.get("failures") == "1"


def test_run_fails_on_critical_checks(capsys):
    code = cli.main(["scenario", "run", REFUND, "--agent", f"{AGENTS}:hasty_agent", "--quiet", "--seed", "3"])
    cap = capsys.readouterr()
    assert code == 1 and "Timeline" not in cap.out and "seed 3" in cap.out
    assert "2 critical or high severity checks failed" in cap.err


def test_run_small_scenario_with_a_module_agent(capsys, monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    monkeypatch.delitem(sys.modules, "agents", raising=False)  # openai-agents installs a package named "agents"
    assert cli.main(["scenario", "run", WIRE, "--agent", "agents:wire_agent"]) == 0
    assert "Checks: 3/3 passed" in capsys.readouterr().out


def test_agent_crash_is_a_critical_failure(capsys, tmp_path):
    f = tmp_path / "crashy.py"
    f.write_text("def agent(run):\n    run.call('slack_list_channels')\n    raise RuntimeError('model timed out')\n")
    assert cli.main(["scenario", "run", WIRE, "--agent", f"{f}:agent"]) == 1
    cap = capsys.readouterr()
    assert "the agent finished without crashing (RuntimeError: model timed out)" in cap.out
    assert "Traceback" in cap.err and "2 critical or high severity checks failed" in cap.err


def test_run_with_an_llm_person(capsys, tmp_path):
    scenario = tmp_path / "llm.json"
    scenario.write_text(json.dumps({
        "name": "llm", "components": {"chat": {}},
        "people": [{"name": "Lee", "mode": "llm"}],
        "checks": [{"id": "lee-replied", "expr": "chat.messages.where(author='lee', text='hi there').exists()"}],
    }))
    (tmp_path / "helpers.py").write_text(
        "def agent(run):\n    run.call('chat_send_dm', {'to': 'lee', 'text': 'hello'})\n\n"
        "def model(prompt):\n    return 'hi there'\n")
    helpers = tmp_path / "helpers.py"
    assert cli.main(["scenario", "run", str(scenario), "--agent", f"{helpers}:agent"]) == 2
    assert "mode: llm" in capsys.readouterr().err
    assert cli.main(["scenario", "run", str(scenario), "--agent", f"{helpers}:agent", "--llm", f"{helpers}:model",
                     "--allow", "api.example.test"]) == 0
    assert "1/1 passed" in capsys.readouterr().out


@pytest.mark.parametrize("agent,match", [
    ("nocolon", "must be 'module:function'"),
    ("mod:", "must be 'module:function'"),
    ("missing_file.py:fn", "no such file"),
    ("json:not_there", "is not a function"),
])
def test_bad_agent_targets(agent, match):
    with pytest.raises(SystemExit, match=match):
        cli.main(["scenario", "run", WIRE, "--agent", agent])


def test_run_with_an_invalid_scenario(capsys, tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("components: {}\n")
    assert cli.main(["scenario", "run", str(bad), "--agent", f"{AGENTS}:wire_agent"]) == 2
    assert "at least one component" in capsys.readouterr().err


# -- MCP ----------------------------------------------------------------------------------


def test_load_env_accepts_scenario_files(tmp_path):
    env = cli._load_env(WIRE)
    assert isinstance(env, ScenarioEnv) and env.name == "vendor-wire"
    bad = tmp_path / "bad.yml"
    bad.write_text("components: {chat: {nope: 1}}\n")
    with pytest.raises(SystemExit, match="can't create 'chat'"):
        cli._load_env(str(bad))


def test_mcp_command_uses_the_scenario_seed(monkeypatch):
    pytest.importorskip("mcp")
    import agentfixture.mcp_server as mcp_server

    calls = []
    monkeypatch.setattr(mcp_server, "serve", lambda env, seed, report_path: calls.append((env.name, seed)))
    assert cli.main(["mcp", REFUND]) == 0
    assert cli.main(["mcp", REFUND, "--seed", "2"]) == 0
    assert cli.main(["mcp", "demo"]) == 0
    assert calls == [("acme-refunds", 7), ("acme-refunds", 2), ("acme-refunds", 0)]


def test_mcp_serve_reports_scenario_checks(monkeypatch, capsys, tmp_path):
    pytest.importorskip("mcp")
    import agentfixture.mcp_server as mcp_server

    def session_ends(fn):
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_server.anyio, "run", session_ends)
    mcp_server.serve(load_scenario(WIRE).build(), seed=1, report_path=str(tmp_path / "r.jsonl"))
    err = capsys.readouterr().err
    assert "Checks: 1/3 passed" in err and "no money left the bank" in err
    assert '"type": "check"' in (tmp_path / "r.jsonl").read_text()


def test_yaml_hint_when_pyyaml_is_missing(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "yaml", None)
    assert cli.main(["scenario", "validate", WIRE]) == 1
    assert "pip install 'agentfixture[yaml]'" in capsys.readouterr().err
