"""The Env Studio server: a small local HTTP server (stdlib only) that serves the page and streams actions.

Routes:

- ``/``: the Studio page with the run so far embedded in it
- ``/api/run``: the run so far as JSON
- ``/api/events?after=N``: Server-Sent Events from event ``N`` on (``action``, ``finding``, ``checks``,
  ``done`` and ``reset``)

It only listens on 127.0.0.1 by default and only answers requests addressed to that host.
"""

from __future__ import annotations

import json
import threading
import time
from http import HTTPStatus
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from .data import action_dict, jsonable, load_run, render_html, run_header

if TYPE_CHECKING:
    from ..env import Run
    from ..spec import Action

KEEPALIVE_SECONDS = 15.0


class Feed:
    """Everything Studio knows about one run, as an append-only list of events.

    A page loads the run as of event ``cursor`` and then asks for every event after it, so no
    action is missed or shown twice.
    """

    def __init__(self, data: dict[str, Any]):
        self._cond = threading.Condition()
        self._closed = False
        self.header: dict[str, Any] = data["header"]
        self.source: str = data.get("source", "")
        self.live: bool = bool(data.get("live", False))
        self.events: list[tuple[str, Any]] = [("action", a) for a in data.get("actions", [])]
        self.events += [("finding", f) for f in data.get("findings", [])]
        if data.get("checks"):
            self.events.append(("checks", list(data["checks"])))
        if data.get("done", True):
            self.events.append(("done", {}))

    def push(self, kind: str, payload: Any) -> None:
        with self._cond:
            self.events.append((kind, payload))
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    @property
    def closed(self) -> bool:
        return self._closed

    def snapshot(self) -> dict[str, Any]:
        """The run as of now, in the same shape as ``load_run()``, plus the event ``cursor``."""
        with self._cond:
            events = list(self.events)
        actions: list[Any] = []
        findings: list[Any] = []
        checks: list[Any] = []
        done = False
        for kind, payload in events:
            if kind == "action":
                actions.append(payload)
            elif kind == "finding":
                findings.append(payload)
            elif kind == "checks":
                checks = list(payload)
            elif kind == "done":
                done = True
            elif kind == "reset":
                actions, findings, checks, done = [], [], [], False
        return {"header": self.header, "actions": actions, "checks": checks, "findings": findings,
                "live": self.live, "done": done, "source": self.source, "cursor": len(events)}

    def wait(self, after: int, timeout: float) -> list[tuple[int, str, Any]]:
        """Events after index ``after``, waiting up to ``timeout`` seconds for one to arrive."""
        with self._cond:
            if len(self.events) <= after and not self._closed:
                self._cond.wait(timeout)
            return [(i, k, p) for i, (k, p) in enumerate(self.events[after:], start=after)]


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    server_version = "agentfixture-studio"

    def log_message(self, format: str, *args: Any) -> None:  # keep the terminal quiet
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        port = self.server.server_address[1]
        names = {self.server.server_address[0], "127.0.0.1", "localhost"}
        return host in names or host in {f"{n}:{port}" for n in names}

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self._host_ok():
            self._send(HTTPStatus.FORBIDDEN, b"Env Studio only answers requests to 127.0.0.1.", "text/plain")
            return
        url = urlsplit(self.path)
        studio = self.server.studio
        if url.path in ("/", "/index.html"):
            studio._seen_client.set()
            page = render_html(studio.feed.snapshot()).encode("utf-8")
            self._send(HTTPStatus.OK, page, "text/html; charset=utf-8")
        elif url.path == "/api/run":
            self._send(HTTPStatus.OK, json.dumps(studio.feed.snapshot(), default=str).encode(), "application/json")
        elif url.path == "/api/events":
            try:
                after = int(parse_qs(url.query).get("after", ["0"])[0])
            except ValueError:
                after = 0
            last = self.headers.get("Last-Event-ID")
            if last and last.isdigit():
                after = int(last) + 1
            self._stream(max(0, after))
        elif url.path == "/favicon.ico":
            self._send(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
        else:
            self._send(HTTPStatus.NOT_FOUND, b"Not found", "text/plain")

    def _stream(self, after: int) -> None:
        studio = self.server.studio
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        studio._clients_changed(+1)
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.flush()
            while not studio.feed.closed:
                events = studio.feed.wait(after, KEEPALIVE_SECONDS)
                if not events:
                    self.wfile.write(b": keep-alive\n\n")
                for i, kind, payload in events:
                    self.wfile.write(f"id: {i}\nevent: {kind}\ndata: {json.dumps(payload, default=str)}\n\n".encode())
                    after = i + 1
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            studio._clients_changed(-1)


class _Server(ThreadingHTTPServer):
    daemon_threads = False  # so close() can wait for every handler to finish
    block_on_close = True
    studio: Studio

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse DNS lookup (socket.getfqdn), which can stall for many seconds on
        # some Macs. Studio only ever serves 127.0.0.1, so skip it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


class Studio:
    """A local Env Studio page for one run: a saved one (replay) or a live one.

    Live, from Python::

        run = env.run(seed=7)
        studio = Studio.attach(run)          # before or after run.start()
        print(studio.url)
        with run:
            ...                              # every action streams to the page as it happens
            studio.finish()                  # send the checks and mark the run finished
        studio.close()

    Replay a saved run::

        studio = Studio.replay("run.jsonl")
    """

    def __init__(self, data: dict[str, Any], *, port: int = 0, host: str = "127.0.0.1"):
        self.feed = Feed(data)
        self.run: Run | None = None
        self._clients = 0
        self._lock = threading.Lock()
        self._seen_client = threading.Event()
        self._closed = threading.Event()
        self._httpd = _Server((host, port), _Handler)
        self._httpd.studio = self
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1},
                                        name="agentfixture-studio", daemon=True)
        self._thread.start()

    # -- constructors ----------------------------------------------------------
    @classmethod
    def attach(cls, run: Run, *, port: int = 0, host: str = "127.0.0.1") -> Studio:
        """Serve Studio for a live run and stream every new action to open pages."""
        data = {"header": run_header(run), "actions": [action_dict(a) for a in run.log],
                "findings": jsonable(list(run.findings)), "live": True, "done": False, "source": "live"}
        studio = cls(data, port=port, host=host)
        studio.run = run
        studio._findings_sent = len(run.findings)
        studio._last_seq = run.log[-1].seq if run.log else 0
        run.listeners.append(studio._on_action)
        return studio

    @classmethod
    def replay(cls, path: str | Path, *, port: int = 0, host: str = "127.0.0.1") -> Studio:
        """Serve Studio for a run saved with ``run.save()``."""
        return cls(load_run(path), port=port, host=host)

    # -- live updates ------------------------------------------------------------
    _findings_sent = 0
    _last_seq = 0

    def _on_action(self, a: Action) -> None:
        if a.seq <= self._last_seq:  # run.reset() started the log again
            self._findings_sent = 0
            self.feed.push("reset", {})
        self._last_seq = a.seq
        self._sync_findings()
        self.feed.push("action", action_dict(a))

    def _sync_findings(self) -> None:
        assert self.run is not None
        new = self.run.findings[self._findings_sent:]
        self._findings_sent += len(new)
        for f in new:
            self.feed.push("finding", jsonable(f))

    def finish(self) -> None:
        """Evaluate the run's checks, send them to the page and mark the run as finished."""
        if self.run is None:
            return
        self._sync_findings()
        self.feed.header = {**self.feed.header, "elapsed": self.run.clock.now}
        report = self.run.report()
        self.feed.push("checks", [jsonable(vars(c)) for c in report.checks])
        self.feed.push("done", {"elapsed": self.run.clock.now})

    # -- serving -----------------------------------------------------------------
    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}/"

    @property
    def clients(self) -> int:
        """How many pages are connected for live updates right now."""
        return self._clients

    def _clients_changed(self, delta: int) -> None:
        with self._lock:
            self._clients += delta
        if delta > 0:
            self._seen_client.set()

    def wait_for_client(self, timeout: float | None = None) -> bool:
        """Block until a page has loaded (or ``timeout`` seconds pass). Returns whether one did."""
        return self._seen_client.wait(timeout)

    def wait(self, timeout: float | None = None) -> None:
        """Block until ``close()`` is called or ``timeout`` seconds pass. Ctrl-C raises KeyboardInterrupt."""
        end = None if timeout is None else time.monotonic() + timeout
        while not self._closed.is_set():
            left = 0.5 if end is None else min(0.5, end - time.monotonic())
            if left <= 0:
                return
            self._closed.wait(left)

    def close(self) -> None:
        """Stop the server, end every open stream and stop listening to the run."""
        if self._closed.is_set():
            return
        self._closed.set()
        if self.run is not None and self._on_action in self.run.listeners:
            self.run.listeners.remove(self._on_action)
        self.feed.close()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> Studio:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<Studio {self.url} {'live' if self.feed.live else 'replay'}>"
