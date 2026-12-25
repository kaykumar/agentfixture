"""``agentfixture connect <client>``: add agentfixture to a client's MCP config, so it finds the tools with no code.

    agentfixture connect claude-code          # .mcp.json (Claude Code, and the Claude Agent SDK)
    agentfixture connect cursor               # .cursor/mcp.json
    agentfixture connect vscode               # .vscode/mcp.json
    agentfixture connect claude-desktop       # the user's claude_desktop_config.json

The entry starts ``agentfixture mcp --config <file> [--profile <p>] [--report <path>]`` over stdio. Other servers
in the file are kept as they are.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

DEFAULT_REPORT = ".agentfixture/mcp-run.jsonl"


def _claude_desktop_path() -> Path:
    # https://modelcontextprotocol.io/docs/develop/connect-local-servers
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform.startswith("win"):
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Claude" / \
            "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


@dataclass(frozen=True)
class Client:
    label: str
    key: str  # the mapping of servers in the file
    project_file: str | None = None  # relative to the project; None for user-level files
    user_file: Callable[[], Path] | None = None
    typed: bool = True  # write "type": "stdio"
    hint: str = ""


CLIENTS: dict[str, Client] = {
    "claude-code": Client(
        "Claude Code", "mcpServers", ".mcp.json",
        hint="Claude Code asks you to approve the server the next time it starts in this folder. The Claude Agent SDK "
             "loads .mcp.json too, through the \"project\" setting source (on by default for query(); if you set "
             "setting_sources, include \"project\")."),
    "cursor": Client("Cursor", "mcpServers", ".cursor/mcp.json",
                     hint="Cursor lists it under Settings > MCP; turn it on there if it isn't."),
    "vscode": Client("VS Code", "servers", ".vscode/mcp.json",
                     hint="VS Code shows it in the MCP servers list; start it there or from the file."),
    "claude-desktop": Client("Claude Desktop", "mcpServers", user_file=_claude_desktop_path, typed=False,
                             hint="Quit and reopen Claude Desktop to load it."),
    # Windsurf's config location isn't documented anywhere we could check, so we only print the entry.
    "windsurf": Client("Windsurf", "mcpServers", typed=False,
                       hint="Paste it into Windsurf's MCP config (Cascade's MCP settings)."),
}


class ConnectError(Exception):
    pass


def server_entry(config: Path, *, profile: str | None = None, report: Path | None = None, use_path: bool = False,
                 typed: bool = True) -> dict[str, Any]:
    """The stdio entry that starts ``agentfixture mcp`` for ``config``. Paths are absolute, since clients start
    servers from a folder of their choosing."""
    args = ["mcp", "--config", str(config.resolve())]
    if profile:
        args += ["--profile", profile]
    if report is not None:
        args += ["--report", str(report.resolve())]
    entry: dict[str, Any] = {"type": "stdio"} if typed else {}
    if use_path:
        entry.update(command="agentfixture", args=args)
    else:
        entry.update(command=sys.executable, args=["-m", "agentfixture.cli", *args])
    return entry


def target_file(client: Client, project: Path) -> Path | None:
    if client.project_file:
        root = project.resolve()
        path = (root / client.project_file).resolve()  # resolves symlinks such as a linked .cursor folder
        if root != path and root not in path.parents:
            raise ConnectError(f"{root / client.project_file} points outside the project ({path}); not writing it")
        return path
    return client.user_file() if client.user_file else None


def _indent(text: str) -> int:
    for line in text.splitlines()[1:]:
        stripped = line.lstrip(" ")
        if stripped and len(stripped) != len(line):
            return len(line) - len(stripped)
    return 2


def _read(path: Path) -> tuple[dict[str, Any], int]:
    if not path.exists():
        return {}, 2
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}, 2
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ConnectError(f"{path} isn't plain JSON ({e}); add the entry by hand (agentfixture connect ... --print)")
    if not isinstance(data, dict):
        raise ConnectError(f"{path} doesn't hold a JSON object; add the entry by hand")
    return data, _indent(text)


def _write(path: Path, data: dict[str, Any], indent: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")


def add(path: Path, key: str, name: str, entry: dict[str, Any]) -> bool:
    """Add or replace one server in ``path``. Returns False if it was already exactly that."""
    data, indent = _read(path)
    servers = data.setdefault(key, {})
    if not isinstance(servers, dict):
        raise ConnectError(f"{path}: {key!r} isn't a JSON object; fix the file first")
    if servers.get(name) == entry:
        return False
    servers[name] = entry
    _write(path, data, indent)
    return True


def remove(path: Path, key: str, name: str) -> bool:
    """Remove one server from ``path``. Returns False if it wasn't there."""
    data, indent = _read(path)
    servers = data.get(key)
    if not isinstance(servers, dict) or name not in servers:
        return False
    del servers[name]
    _write(path, data, indent)
    return True


def connect(client_name: str, *, project: Path, config: str = "agentfixture.yaml", profile: str | None = None,
        name: str = "agentfixture", report: str | None = DEFAULT_REPORT, use_path: bool = False,
        print_only: bool = False, uninstall: bool = False, out: Callable[[str], Any] = print) -> int:
    """What the CLI command does. Returns the exit code."""
    client = CLIENTS[client_name]
    path = target_file(client, project)
    if uninstall:
        if path is None:
            out(f"Remove {name!r} from {client.label}'s MCP config by hand.")
            return 0
        if remove(path, client.key, name):
            out(f"Removed {name!r} from {path}")
        else:
            out(f"{name!r} isn't in {path}; nothing to do")
        return 0

    config_path = Path(config) if Path(config).is_absolute() else project / config
    if not config_path.is_file():
        raise ConnectError(f"No config file at {config_path}. Create agentfixture.yaml (see docs/PROFILES.md) "
                           "or pass --config")
    report_path = None
    if report:
        report_path = Path(report) if Path(report).is_absolute() else project / report
    entry = server_entry(config_path, profile=profile, report=report_path, use_path=use_path, typed=client.typed)
    snippet = json.dumps({client.key: {name: entry}}, indent=2, ensure_ascii=False)
    if print_only or path is None:
        where = f" (in {path})" if path else ""
        out(f"{client.label}{where}:\n{snippet}")
        if path is None and client.hint:
            out(client.hint)
        return 0
    changed = add(path, client.key, name, entry)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    out(f"{'Added' if changed else 'Already up to date:'} {name!r} {'to' if changed else 'in'} {path}")
    if client.hint:
        out(client.hint)
    return 0
