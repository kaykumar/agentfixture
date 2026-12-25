"""Serve a live run's tools over MCP (streamable HTTP) from a background thread.

    url = run.serve_mcp()          # http://127.0.0.1:<port>/mcp, stopped by run.stop()

Unlike ``agentfixture mcp``, which builds its own run in a new process, this serves *this* run, so every call
lands in its log, checks and policy. Needs the ``mcp`` package, 1.8 or later (1.x or 2.x); uvicorn comes with it.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import socket
import threading
import time
from typing import Any

PATH = "/mcp"
_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _session_manager_class() -> Any:
    try:
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    except ImportError as e:
        raise ImportError("Serving a run over HTTP needs the mcp package, version 1.8 or later: "
                          "pip install -U 'agentfixture[mcp]'") from e
    return StreamableHTTPSessionManager


def _security_settings(host: str, port: int) -> Any:
    """DNS rebinding protection for a loopback server: only local Host and Origin headers get in."""
    if not _is_loopback(host):
        return None
    try:
        from mcp.server.transport_security import TransportSecuritySettings
    except ImportError:  # pragma: no cover - mcp 1.8 had no such settings
        return None
    names = {host, "localhost", "127.0.0.1", "[::1]"} if ":" not in host else {f"[{host}]", "localhost", "[::1]"}
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{n}:{port}" for n in names],
        allowed_origins=[f"http://{n}:{port}" for n in names],
    )


class MCPHTTPServer:
    """One run's tools over streamable HTTP, served by uvicorn in a daemon thread. Use ``run.serve_mcp()``."""

    def __init__(self, run: Any, host: str = "127.0.0.1", port: int = 0):
        self.run = run
        self.host = host
        self.port = port
        self.url = ""
        self._thread: threading.Thread | None = None
        self._uvicorn: Any = None
        self._error: BaseException | None = None

    def start(self, timeout: float = 10.0) -> "MCPHTTPServer":
        manager_cls = _session_manager_class()
        import uvicorn

        from .mcp_server import build_server

        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.host, self.port))
        except OSError:
            sock.close()
            raise
        self.port = sock.getsockname()[1]
        shown = f"[{self.host}]" if ":" in self.host else self.host
        self.url = f"http://{shown}:{self.port}{PATH}"

        # Stateless with JSON responses: each POST gets its answer and no stream stays open, so the server
        # stops promptly and any MCP client (1.x or 2.x, Python or TypeScript) can talk to it.
        kwargs: dict[str, Any] = {"app": build_server(self.run), "stateless": True, "json_response": True}
        security = _security_settings(self.host, self.port)
        if security is not None and "security_settings" in inspect.signature(manager_cls.__init__).parameters:
            kwargs["security_settings"] = security
        manager = manager_cls(**kwargs)

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] == "http" and scope["path"].rstrip("/") == PATH:
                await manager.handle_request(scope, receive, send)
                return
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": f"Not found. MCP is served at {PATH}".encode()})

        config = uvicorn.Config(app, lifespan="off", ws="none", log_config=None, log_level="warning",
                                access_log=False)
        self._uvicorn = server = uvicorn.Server(config)

        async def main() -> None:
            async with manager.run():
                await server.serve(sockets=[sock])

        def target() -> None:
            try:
                asyncio.run(main())
            except BaseException as e:  # pragma: no cover - surfaced by start() below
                self._error = e
            finally:
                sock.close()

        self._thread = threading.Thread(target=target, name=f"agentfixture-mcp-{self.port}", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:  # pragma: no cover - startup failure
                self.stop()
                raise RuntimeError(f"The MCP server didn't start: {self._error!r}")
            time.sleep(0.01)
        return self

    def stop(self, timeout: float = 5.0) -> None:
        thread, server = self._thread, self._uvicorn
        self._thread = None
        if thread is None or server is None:
            return
        server.should_exit = True
        thread.join(timeout)
        if thread.is_alive():  # pragma: no cover - only when a request hangs
            server.force_exit = True
            thread.join(timeout)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()
