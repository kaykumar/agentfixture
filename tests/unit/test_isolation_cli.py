"""``agentfixture isolate`` and how isolation findings show up in reports, with run.isolated() stubbed out."""

import json

import pytest

from agentfixture import Env, ProductionCredentialsError, cli
from agentfixture.components import Teams
from agentfixture.env import Run
from agentfixture.isolation import IsolatedResult, IsolationError
from agentfixture.scenario.junit import junit_xml


@pytest.fixture
def isolated(monkeypatch):
    """Replace Run.isolated; ``calls`` gets each call, ``outcome`` decides what happens."""
    state = {"calls": [], "outcome": IsolatedResult(0), "blocks": []}

    def fake(self, cmd, *, image, timeout=None, capture=False, **options):
        state["calls"].append({"cmd": cmd, "image": image, "timeout": timeout, **options})
        for host, port, via in state["blocks"]:
            self._on_blocked(host, port, via=via)
        if isinstance(state["outcome"], Exception):
            raise state["outcome"]
        return state["outcome"]

    monkeypatch.setattr(Run, "isolated", fake)
    return state


def test_isolate_runs_the_command(isolated, tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "agentfixture.json"
    cfg.write_text(json.dumps({"components": {"teams": "agentfixture.components.chat:Teams"}, "profiles": {"test": {"default": "sim"}}}))
    monkeypatch.setenv("MY_MODEL_KEY", "abc")
    report = tmp_path / "run.jsonl"
    code = cli.main(["isolate", "--config", str(cfg), "--image", "python:3.12-slim", "--allow", "api.example",
                     "-e", "MY_MODEL_KEY", "-e", "MODE=eval", "-v", ".:/app:ro", "-w", "/app",
                     "--docker-arg=--memory=1g", "--timeout", "60", "--report", str(report), "--quiet",
                     "--", "python", "agent.py", "--", "--flag"])
    assert code == 0
    call = isolated["calls"][0]
    assert call["cmd"] == ["python", "agent.py", "--", "--flag"] and call["image"] == "python:3.12-slim"
    assert call["allow"] == ["api.example"] and call["env"] == {"MY_MODEL_KEY": "abc", "MODE": "eval"}
    assert call["volumes"] == [".:/app:ro"] and call["workdir"] == "/app" and call["docker_args"] == ["--memory=1g"]
    assert call["timeout"] == 60 and call["mcp"] is None and "sidecar_image" not in call
    assert report.exists() and "Saved the run" in capsys.readouterr().out


def test_isolate_exit_codes(isolated, capsys):
    base = ["isolate", "demo", "--image", "img", "--no-mcp", "--sidecar-image", "python:3.13-alpine", "--quiet"]
    assert cli.main([*base, "--", "true"]) == 0
    assert isolated["calls"][0]["mcp"] is False and isolated["calls"][0]["sidecar_image"] == "python:3.13-alpine"
    assert "allow" not in isolated["calls"][0]  # the environment's own allow-list applies

    isolated["outcome"] = IsolatedResult(7)
    assert cli.main([*base, "--", "false"]) == 7

    isolated["outcome"] = IsolatedResult(124, timed_out=True)
    assert cli.main([*base, "--timeout", "1.5", "--", "sleep", "9"]) == 124
    assert "timed out after 1.5s" in capsys.readouterr().err

    isolated["outcome"] = IsolatedResult(0)
    isolated["blocks"] = [("evil.example", 443, "proxy"), ("leak.example", None, "dns")]
    assert cli.main([*base, "--", "true"]) == 1
    out, err = capsys.readouterr()
    assert "evil.example:443 from the isolated container" in out and "leak.example (DNS lookup)" in out
    assert "tried to reach 2 blocked hosts" in err

    isolated["blocks"] = []
    isolated["outcome"] = IsolationError("Container isolation needs Docker")
    assert cli.main([*base, "--", "true"]) == 2
    assert "needs Docker" in capsys.readouterr().err
    isolated["outcome"] = ProductionCredentialsError("STRIPE_KEY looks like a Stripe live secret key")
    assert cli.main([*base, "--", "true"]) == 2
    assert "STRIPE_KEY" in capsys.readouterr().err


def test_isolate_usage_errors(isolated, monkeypatch):
    monkeypatch.delenv("AF_NOT_SET", raising=False)
    with pytest.raises(SystemExit, match="after --"):
        cli.main(["isolate", "demo", "--image", "img"])
    with pytest.raises(SystemExit, match="either TARGET or --config"):
        cli.main(["isolate", "demo", "--config", "x.yaml", "--image", "img", "--", "a"])
    with pytest.raises(SystemExit, match="Give a TARGET"):
        cli.main(["isolate", "--image", "img", "--", "a"])
    with pytest.raises(SystemExit, match="no such variable"):
        cli.main(["isolate", "demo", "--image", "img", "-e", "AF_NOT_SET", "--", "a"])
    with pytest.raises(SystemExit, match="KEY=VALUE"):
        cli.main(["isolate", "demo", "--image", "img", "-e", "=x", "--", "a"])
    assert isolated["calls"] == []


def test_isolate_with_a_module_target_and_only(isolated, tmp_path, monkeypatch):
    (tmp_path / "isoenvs.py").write_text(
        "from agentfixture import Env\nfrom agentfixture.components import Teams, Email\n"
        "def build():\n    return Env.builder('m').with_(Teams({'S': ['a']}), Email()).build()\n")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["isolate", "isoenvs:build", "--only", "teams", "--image", "img", "--seed", "3", "--quiet",
                     "--", "run"]) == 0


def test_report_and_junit_show_dns_findings():
    env = Env.builder("r").with_(Teams({"S": ["a"]})).build()
    with env.run() as run:
        run._on_blocked("leak.example", None, via="dns")
        run._on_blocked("evil.example", 443, via="proxy")
        run._on_blocked("plain.example", 80)
    text = str(run.report())
    assert "leak.example (DNS lookup) from the isolated container" in text
    assert "evil.example:443 from the isolated container" in text
    assert "plain.example:80 at" in text
    assert run.log[-3].error == "blocked connection to leak.example (DNS lookup)"
    xml = junit_xml(run.report())
    assert "leak.example (DNS lookup)" in xml and "evil.example:443" in xml
