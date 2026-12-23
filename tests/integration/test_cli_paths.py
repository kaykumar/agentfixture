"""The CLI's other paths: full demo output, help, version, component listing and loading envs for MCP."""

import sys
import textwrap

import pytest

from agentfixture import __version__, cli
from agentfixture.registry import ComponentInfo


def test_demo_full_output(capsys):
    assert cli.main(["demo", "--seed", "7"]) == 0
    out = capsys.readouterr().out
    for part in ("Agent policy:", "What happened:", "The world afterwards:", "[payments]", "5/6 passed",
                 "One check failed on purpose"):
        assert part in out


def test_help_and_version(capsys):
    assert cli.main([]) == 0
    assert "usage: agentfixture" in capsys.readouterr().out
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"agentfixture {__version__}"
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0


def test_style_only_on_a_terminal(monkeypatch):
    class Tty:
        def isatty(self):
            return True

    assert cli._style("x", cli.BOLD) == "x"  # captured output isn't a terminal
    monkeypatch.setattr(cli.sys, "stdout", Tty())
    assert cli._style("x", cli.BOLD) == f"{cli.BOLD}x{cli.RESET}"


def test_components_listing_variants(monkeypatch, capsys):
    import agentfixture.registry as registry

    infos = [ComponentInfo("teams", "m:a", "agentfixture", "Team chat"),
             ComponentInfo("robinhood", "r:a", "agentfixture-robinhood", "Brokerage"),
             ComponentInfo("broken", "b:a", "agentfixture-broken", "", error="ImportError('x')")]
    monkeypatch.setattr(registry, "discover", lambda: infos)
    assert cli.main(["components"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["teams", "Team", "chat"]
    assert "(agentfixture-robinhood)" in out[1] and "[failed to load: ImportError('x')]" in out[2]

    monkeypatch.setattr(registry, "discover", lambda: [])
    assert cli.main(["components"]) == 0
    assert "No components installed." in capsys.readouterr().out


def test_new_rejects_bad_names(tmp_path, capsys):
    assert cli.main(["new", "component", "9lives", "--dir", str(tmp_path)]) == 2
    assert "error: Name must start with a letter" in capsys.readouterr().err


@pytest.fixture
def envs_module(tmp_path, monkeypatch):
    (tmp_path / "my_envs.py").write_text(textwrap.dedent("""
        from agentfixture import Env
        from agentfixture.components import Chat

        support_env = Env.builder("support").with_(Chat()).build()

        def make_env():
            return Env.builder("made").with_(Chat()).build()

        not_an_env = 42
    """))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    yield
    sys.modules.pop("my_envs", None)


def test_load_env_targets(envs_module):
    assert cli._load_env("demo").name == "acme-refunds"
    assert cli._load_env("my_envs:support_env").name == "support"
    assert cli._load_env("my_envs:make_env").name == "made"
    with pytest.raises(SystemExit, match="is not an agentfixture Env"):
        cli._load_env("my_envs:not_an_env")
    with pytest.raises(SystemExit, match="TARGET must be"):
        cli._load_env("no_colon")


def test_mcp_command_wires_up_serve(envs_module, monkeypatch):
    import agentfixture.mcp_server as mcp_server

    calls = []
    monkeypatch.setattr(mcp_server, "serve", lambda env, seed, report_path: calls.append((env.name, seed, report_path)))
    assert cli.main(["mcp", "my_envs:support_env", "--seed", "4", "--report", "r.jsonl"]) == 0
    assert calls == [("support", 4, "r.jsonl")]


def test_mcp_command_without_the_extra(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "agentfixture.mcp_server", None)  # makes the import fail
    assert cli.main(["mcp", "demo"]) == 2
    assert "pip install 'agentfixture[mcp]'" in capsys.readouterr().err
