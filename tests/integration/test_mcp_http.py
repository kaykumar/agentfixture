"""run.serve_mcp() / run.tools("mcp"): the live run over streamable HTTP (mcp 1.x and 2.x), from a thread."""

import json
import threading
import urllib.error
import urllib.request

import pytest

pytest.importorskip("mcp")
pytest.importorskip("uvicorn")
anyio = pytest.importorskip("anyio")

import mcp.client.streamable_http as http  # noqa: E402
from mcp import ClientSession  # noqa: E402

from agentfixture import mcp_http  # noqa: E402
from agentfixture.demo import build_env  # noqa: E402

if not hasattr(http, "streamable_http_client") and not hasattr(http, "streamablehttp_client"):  # pragma: no cover
    pytest.skip("this mcp has no streamable HTTP client", allow_module_level=True)

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


def _is_error(result):
    return result.is_error if hasattr(result, "is_error") else result.isError


def _session_calls(url, calls):
    fn = getattr(http, "streamable_http_client", None) or http.streamablehttp_client
    out = {}

    async def go():
        async with fn(url) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                out["tools"] = {t.name for t in (await session.list_tools()).tools}
                out["results"] = [await session.call_tool(n, a) for n, a in calls]

    anyio.run(go)
    return out["tools"], out["results"]


def _post(url, body, **headers):
    for attempt in range(3):  # see _post_once: a reset on an error response is a race, not a result
        try:
            return _post_once(url, body, **headers)
        except ConnectionResetError:  # pragma: no cover - timing dependent
            if attempt == 2:
                raise


def _post_once(url, body, **headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "content-type": "application/json", "accept": "application/json, text/event-stream", **headers})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode()
        except ConnectionResetError:  # pragma: no cover - timing dependent
            # The server answers an unknown path or bad Host/Origin before reading the request body and then
            # closes; Linux may reset the connection before the error body is read. The status is what counts.
            return e.code, ""


def test_serve_mcp_serves_this_run():
    run = build_env().run(seed=1)  # serve_mcp starts the run
    url = run.serve_mcp()
    try:
        assert run._started and url.startswith("http://127.0.0.1:") and url.endswith("/mcp")
        assert run.serve_mcp() == url and run.tools("mcp") == {"type": "http", "url": url}  # idempotent
        names, (ok, bad, waited) = _session_calls(url, [
            ("payments_get_charge", {"charge_id": "ch_77"}),
            ("payments_get_charge", {"charge_id": "nope"}),
            ("world_wait", {"minutes": 1}),
        ])
        assert {"teams_post_message", "payments_create_refund", "world_wait"} <= names
        assert not _is_error(ok) and json.loads(ok.content[0].text)["amount"] == "900.00"
        assert _is_error(bad) and "charge_not_found" in bad.content[0].text
        assert json.loads(waited.content[0].text)["waited_minutes"] == 1
        # the calls landed in this run, not a copy
        assert run.actions.where(actor="agent", op="get_charge").count() == 2
        # a second client sees the same world
        _session_calls(url, [("payments_get_charge", {"charge_id": "ch_77"})])
        assert run.actions.where(actor="agent", op="get_charge").count() == 3
    finally:
        run.stop()
    assert run._mcp_http is None
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(url, timeout=2)
    run.stop()  # stopping twice is fine


def test_plain_http_clients_paths_and_dns_rebinding():
    with build_env().run(seed=1) as run:
        url = run.tools("mcp", port=0)["url"]
        status, body = _post(url, INIT)
        assert status == 200 and "agentfixture" in body
        status, body = _post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                   "params": {"name": "payments_get_charge", "arguments": {"charge_id": "ch_77"}}})
        assert status == 200 and "900.00" in body
        assert _post(url + "/", INIT)[0] == 200  # trailing slash too
        assert _post(url.replace("/mcp", "/other"), INIT)[0] == 404
        # a web page can't drive the local server through DNS rebinding
        assert _post(url, INIT, host="evil.example")[0] == 421
        assert _post(url, INIT, origin="http://evil.example")[0] == 403
        assert _post(url, INIT, origin=url.rsplit("/", 1)[0])[0] == 200


def test_concurrent_clients_are_serialised():
    with build_env().run(seed=1) as run:
        url = run.serve_mcp()
        errors = []

        def worker():
            try:
                for _ in range(5):
                    assert _post(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": "payments_get_charge", "arguments": {"charge_id": "ch_77"}}})[0] == 200
            except Exception as e:  # pragma: no cover - only on failure
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors and run.actions.where(actor="agent", op="get_charge").count() == 20


def test_restart_after_stop_and_options():
    run = build_env().run(seed=1)
    first = run.serve_mcp()
    run.stop()
    second = run.serve_mcp(host="localhost")
    try:
        assert second != first and second.startswith("http://localhost:")
        assert _post(second, INIT)[0] == 200
        with pytest.raises(ValueError, match="world tools"):
            run.tools("mcp", include_world_tools=False)
    finally:
        run.stop()


def test_ipv6_and_non_loopback_hosts():
    assert mcp_http._security_settings("0.0.0.0", 1) is None
    assert mcp_http._is_loopback("::1") and mcp_http._is_loopback("localhost") and not mcp_http._is_loopback("x.y")
    settings = mcp_http._security_settings("::1", 8)
    if settings is not None:
        assert "[::1]:8" in settings.allowed_hosts
    try:
        server = mcp_http.MCPHTTPServer(build_env().run(seed=1).start(), host="::1").start()
    except OSError:  # pragma: no cover - no IPv6 on this machine
        pytest.skip("no IPv6 loopback")
    try:
        assert server.url.startswith("http://[::1]:") and server.running
        assert _post(server.url, INIT)[0] == 200
    finally:
        server.stop()
        server.run.stop()
    assert not server.running
    server.stop()


def test_port_in_use_and_old_mcp(monkeypatch):
    run = build_env().run(seed=1).start()
    url = run.serve_mcp()
    port = int(url.rsplit(":", 1)[1].split("/")[0])
    try:
        with pytest.raises(OSError):
            mcp_http.MCPHTTPServer(run, port=port).start()
    finally:
        run.stop()
    import builtins

    real_import = builtins.__import__

    def no_manager(name, *args, **kwargs):
        if name == "mcp.server.streamable_http_manager":
            raise ImportError("no streamable HTTP in this mcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_manager)
    with build_env().run(seed=1) as run, pytest.raises(ImportError, match="version 1.8 or later"):
        run.serve_mcp()
    assert run._mcp_http is None
