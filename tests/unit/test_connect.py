"""agentfixture connect <client>: write the project's MCP config without touching other servers."""

import json
import os
import sys
from pathlib import Path

import pytest

from agentfixture import connect as con
from agentfixture.cli import main


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "agentfixture.yaml").write_text("components: {}\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_claude_code_merges_and_keeps_formatting(project, capsys):
    existing = {"mcpServers": {"other": {"command": "x", "args": ["1"]}}, "extra": True}
    (project / ".mcp.json").write_text(json.dumps(existing, indent=4) + "\n")
    assert main(["connect", "claude-code", "--profile", "staging"]) == 0
    text = (project / ".mcp.json").read_text()
    data = json.loads(text)
    assert data["extra"] is True and data["mcpServers"]["other"] == existing["mcpServers"]["other"]
    assert list(data["mcpServers"]) == ["other", "agentfixture"]
    assert text.startswith('{\n    "mcpServers"') and text.endswith("}\n")  # kept 4-space indent
    entry = data["mcpServers"]["agentfixture"]
    assert entry["type"] == "stdio" and entry["command"] == sys.executable
    assert entry["args"] == ["-m", "agentfixture.cli", "mcp", "--config", str((project / "agentfixture.yaml").resolve()),
                             "--profile", "staging", "--report",
                             str((project / ".agentfixture" / "mcp-run.jsonl").resolve())]
    assert (project / ".agentfixture").is_dir()
    out = capsys.readouterr().out
    assert "Added 'agentfixture'" in out and "setting_sources" in out
    # running it again changes nothing
    assert main(["connect", "claude-code", "--profile", "staging"]) == 0
    assert (project / ".mcp.json").read_text() == text and "Already up to date" in capsys.readouterr().out
    # --remove takes out only ours
    assert main(["connect", "claude-code", "--remove"]) == 0
    assert json.loads((project / ".mcp.json").read_text())["mcpServers"] == existing["mcpServers"]
    assert main(["connect", "claude-code", "--remove"]) == 0
    assert "nothing to do" in capsys.readouterr().out


def test_cursor_and_vscode_files(project):
    assert main(["connect", "cursor", "--name", "world", "--use-path", "--no-report"]) == 0
    cursor = json.loads((project / ".cursor" / "mcp.json").read_text())
    assert cursor == {"mcpServers": {"world": {"type": "stdio", "command": "agentfixture", "args": [
        "mcp", "--config", str((project / "agentfixture.yaml").resolve())]}}}
    assert not (project / ".agentfixture").exists()
    assert main(["connect", "vscode", "--config", str(project / "agentfixture.yaml")]) == 0
    vscode = json.loads((project / ".vscode" / "mcp.json").read_text())
    assert list(vscode) == ["servers"] and vscode["servers"]["agentfixture"]["type"] == "stdio"


def test_print_and_print_only_clients(project, capsys):
    assert main(["connect", "vscode", "--print"]) == 0
    out = capsys.readouterr().out
    assert '"servers"' in out and not (project / ".vscode").exists()
    assert main(["connect", "windsurf"]) == 0
    out = capsys.readouterr().out
    assert '"mcpServers"' in out and '"type"' not in out and "Windsurf" in out
    assert main(["connect", "windsurf", "--remove"]) == 0
    assert "by hand" in capsys.readouterr().out


def test_claude_desktop_user_file(project, monkeypatch, tmp_path):
    target = tmp_path / "home" / "claude_desktop_config.json"
    monkeypatch.setitem(con.CLIENTS, "claude-desktop",
                        con.Client("Claude Desktop", "mcpServers", user_file=lambda: target, typed=False))
    assert main(["connect", "claude-desktop"]) == 0
    entry = json.loads(target.read_text())["mcpServers"]["agentfixture"]
    assert "type" not in entry and entry["command"] == sys.executable


@pytest.mark.parametrize("platform, expected", [
    ("darwin", "Library/Application Support/Claude/claude_desktop_config.json"),
    ("linux", ".config/Claude/claude_desktop_config.json"),
    ("win32", "Claude/claude_desktop_config.json"),
])
def test_claude_desktop_paths(monkeypatch, platform, expected):
    monkeypatch.setattr(con.sys, "platform", platform)
    monkeypatch.setenv("APPDATA", str(Path.home() / "Roaming"))
    assert con._claude_desktop_path().as_posix().endswith(expected)


def test_errors(project, capsys, tmp_path):
    assert main(["connect", "cursor", "--config", "missing.yaml"]) == 2
    assert "No config file" in capsys.readouterr().err
    (project / ".mcp.json").write_text("// comments aren't JSON\n{}")
    assert main(["connect", "claude-code"]) == 2
    assert "isn't plain JSON" in capsys.readouterr().err
    (project / ".mcp.json").write_text("[]")
    assert main(["connect", "claude-code"]) == 2
    assert "JSON object" in capsys.readouterr().err
    (project / ".mcp.json").write_text('{"mcpServers": []}')
    assert main(["connect", "claude-code"]) == 2
    assert "isn't a JSON object" in capsys.readouterr().err
    (project / ".mcp.json").write_text("  \n")  # empty files are fine
    assert main(["connect", "claude-code"]) == 0


@pytest.mark.skipif(not hasattr(os, "symlink") or sys.platform.startswith("win"), reason="needs symlinks")
def test_refuses_to_write_outside_the_project(project, tmp_path, capsys):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (project / ".cursor").symlink_to(outside, target_is_directory=True)
    assert main(["connect", "cursor"]) == 2
    assert "outside the project" in capsys.readouterr().err and not (outside / "mcp.json").exists()
