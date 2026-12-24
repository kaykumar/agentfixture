"""Capturing a live MCP server's tools/list, and parity against a live server (a real subprocess)."""

import builtins
import json
import socket
import subprocess
import sys
import time

import pytest

pytest.importorskip("mcp")

from agentfixture import parity as parity_mod  # noqa: E402
from agentfixture.cli import main  # noqa: E402
from agentfixture.demo import build_env  # noqa: E402
from agentfixture.parity import CaptureError, MCPNotInstalled, capture_tools  # noqa: E402

DEMO = f'"{sys.executable}" -m agentfixture.cli mcp demo'


def demo_component(name):
    return next(c for c in build_env().components if c.name == name)


def test_capture_demo_server(tmp_path, capsys):
    data = capture_tools(DEMO)
    names = [t["name"] for t in data["tools"]]
    assert {"teams_post_message", "payments_create_refund", "world_wait"} <= set(names)
    first = data["tools"][0]
    assert set(first) == {"name", "description", "inputSchema"} and first["inputSchema"]["type"] == "object"
    assert data["captured_from"]["server"] == "agentfixture-acme-refunds"

    out = tmp_path / "tools.json"
    assert main(["capture", "--command", DEMO, "-o", str(out)]) == 0
    assert "Saved" in capsys.readouterr().err
    saved = json.loads(out.read_text())
    assert [t["name"] for t in saved["tools"]] == names
    assert main(["capture", "--command", DEMO]) == 0
    assert json.loads(capsys.readouterr().out)["tools"][0]["name"] == names[0]


def test_parity_with_a_captured_server(tmp_path, capsys, monkeypatch):
    data = capture_tools(DEMO)
    # the demo's payments component, compared as the run exposes it, matches its own server
    payments_only = {"tools": [t for t in data["tools"] if t["name"].startswith("payments_")]}
    path = tmp_path / "payments.json"
    path.write_text(json.dumps(payments_only))
    payments = demo_component("payments")
    assert parity_mod.assert_parity(payments, path, exposed=True).ok

    # live, from the command line: the whole server has more tools than one component, so that's drift
    (tmp_path / "demo_parts.py").write_text(
        "from agentfixture.demo import build_env\n"
        "payments = next(c for c in build_env().components if c.name == 'payments')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert main(["parity", "demo_parts:payments", "--against-command", DEMO, "--exposed", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reference"] == "the live server"
    assert "teams_post_message" in report["missing"] and not report["extra"] and not report["changed"]


def test_capture_errors(capsys):
    with pytest.raises(ValueError, match="exactly one"):
        capture_tools()
    with pytest.raises(ValueError, match="exactly one"):
        capture_tools("x", url="http://localhost")
    with pytest.raises(CaptureError, match="Couldn't get the tool list"):
        capture_tools(f'"{sys.executable}" -c "import sys; print(\'oops\', file=sys.stderr)"')
    with pytest.raises(CaptureError, match="empty"):
        capture_tools("   ")
    assert main(["capture", "--command", f'"{sys.executable}" -c "pass"']) == 1
    assert "error:" in capsys.readouterr().err
    assert main(["parity", "chat", "--against-command", f'"{sys.executable}" -c "pass"']) == 2


HTTP_SERVER = """\
import contextlib
import sys

import uvicorn
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.routing import Mount

from agentfixture.demo import build_env
from agentfixture.mcp_server import build_server

run = build_env().run()
run.start()
manager = StreamableHTTPSessionManager(app=build_server(run), stateless=True, json_response=True)


async def handle(scope, receive, send):
    await manager.handle_request(scope, receive, send)


@contextlib.asynccontextmanager
async def lifespan(app):
    async with manager.run():
        yield


app = Starlette(routes=[Mount("/mcp", app=handle)], lifespan=lifespan)
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
"""


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_capture_over_streamable_http(tmp_path, capsys):
    """Serve the demo over streamable HTTP in a subprocess and capture it with --url."""
    pytest.importorskip("uvicorn")
    pytest.importorskip("starlette")
    pytest.importorskip("mcp.server.streamable_http_manager")
    script = tmp_path / "serve_http.py"
    script.write_text(HTTP_SERVER)
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(script), str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    pytest.fail(f"HTTP server didn't start: {proc.stderr.read().decode() if proc.stderr else ''}")
                time.sleep(0.1)
        url = f"http://127.0.0.1:{port}/mcp/"
        data = capture_tools(url=url)
        assert any(t["name"] == "payments_create_refund" for t in data["tools"])
        assert main(["parity", "chat", "--against-url", url]) == 1
        assert "DRIFT" in capsys.readouterr().out
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_http_client_lookup():
    cm = parity_mod._http_client("http://127.0.0.1:9/mcp")
    assert hasattr(cm, "__aenter__")


def test_list_tools_follows_pages():
    import anyio

    class Page:
        def __init__(self, tools, cursor):
            self.tools, self.cursor = tools, cursor

        def model_dump(self, **kw):
            return {"tools": self.tools, "nextCursor": self.cursor}

    class Session:
        def __init__(self):
            self.calls = []

        async def list_tools(self, cursor=None, *, params=None):
            self.calls.append(params.cursor if params else None)
            if params is None:
                return Page([{"name": "a", "description": "A.", "inputSchema": {}, "title": "x"}], "p2")
            return Page([{"name": "b"}], None)

    s = Session()
    tools = anyio.run(parity_mod._list_tools, s)
    assert tools == [{"name": "a", "description": "A.", "inputSchema": {}}, {"name": "b"}] and s.calls == [None, "p2"]


def test_missing_mcp_gives_a_helpful_message(monkeypatch, capsys):
    real_import = builtins.__import__

    def no_mcp(name, *args, **kwargs):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("no mcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_mcp)
    with pytest.raises(MCPNotInstalled, match="agentfixture\\[mcp\\]"):
        capture_tools("anything")
    assert main(["capture", "--command", "anything"]) == 2
    assert "pip install 'agentfixture[mcp]'" in capsys.readouterr().err
    assert main(["parity", "chat", "--against-command", "anything"]) == 2
