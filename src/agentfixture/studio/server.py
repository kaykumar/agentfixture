"""The Env Studio server: a small local HTTP server (stdlib only) that serves the page and streams actions.

Routes:

- ``/``: the Studio page with the run so far embedded in it
- ``/api/run``: the run so far as JSON
- ``/api/events?after=N``: Server-Sent Events from event ``N`` on (``action``, ``finding``, ``checks``,
  ``done`` and ``reset``)
- ``POST /api/act``: post, send a direct message or send an email as one of the run's people (live runs only)

It only listens on 127.0.0.1 by default and only answers requests addressed to that host. ``/api/act`` also needs
the per-server token embedded in the page (``X-Studio-Token``), ``Content-Type: application/json`` and, when the
browser sends one, an ``Origin`` of the Studio server itself.
"""

from __future__ import annotations

import hmac
import json
import secrets
import socketserver
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qs, urlsplit

from ..integrations._common import run_lock
from ..sdk import ToolError
from .data import action_dict, jsonable, load_run, render_html, run_header

if TYPE_CHECKING:
    from ..env import Run
    from ..spec import Action

KEEPALIVE_SECONDS = 15.0
MAX_BODY = 64 * 1024  # bytes in one /api/act request
LIMITS = {"person": 100, "component": 100, "channel": 200, "to": 320, "subject": 300, "text": 10_000}
COMPOSE_KINDS = ("chat", "email")  # component kinds Studio can post into as a person


class ActError(Exception):
    """Studio refused to act as a person: bad input, an unknown person or component, or no live run."""

    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message}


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

    def _names(self) -> set[str]:
        return {str(self.server.server_address[0]), "127.0.0.1", "localhost"}

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        port = self.server.server_address[1]
        names = self._names()
        return host in names or host in {f"{n}:{port}" for n in names}

    def _origin_ok(self) -> bool:
        """No Origin (not a browser, or a same-origin GET) or this server's own origin."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        port = self.server.server_address[1]
        return origin.lower() in {f"http://{n}:{port}" for n in self._names()}

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, default=str).encode(), "application/json")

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
            page = render_html(studio._page_data()).encode("utf-8")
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

    def do_POST(self) -> None:
        self.close_connection = True  # one request per connection keeps error handling simple
        if not self._host_ok():
            self._json(HTTPStatus.FORBIDDEN, {"error": "bad_host", "message": "Env Studio only answers requests to 127.0.0.1."})
            return
        if urlsplit(self.path).path != "/api/act":
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": "Not found"})
            return
        try:
            payload = self._act_payload()
            result, seq = self.server.studio._act(**payload)
        except ActError as e:
            self._json(e.status, e.to_dict())
            return
        except ToolError as e:  # the component refused (not a member, bad address...); it's in the action log
            self._json(HTTPStatus.UNPROCESSABLE_ENTITY, e.to_dict())
            return
        except Exception as e:  # a bug in a component shouldn't leave the page without an answer
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error", "message": repr(e)})
            return
        self._json(HTTPStatus.OK, {"ok": True, "seq": seq, "result": jsonable(result)})

    def _act_payload(self) -> dict[str, Any]:
        """Check the request (live run, origin, content type, token, size) and return its JSON fields."""
        studio = self.server.studio
        if not studio.composable:
            raise ActError(HTTPStatus.FORBIDDEN, "not_live", "Studio can only post into a live run, not a saved one.")
        if not self._origin_ok():
            raise ActError(HTTPStatus.FORBIDDEN, "bad_origin", "Requests must come from the Studio page itself.")
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise ActError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "bad_content_type", "Send JSON with Content-Type: application/json.")
        token = self.headers.get("X-Studio-Token") or ""
        if not hmac.compare_digest(token.encode(), studio._token.encode()):
            raise ActError(HTTPStatus.FORBIDDEN, "bad_token", "Missing or wrong X-Studio-Token. Reload the Studio page.")
        length = self.headers.get("Content-Length")
        if length is None or not (length.isascii() and length.isdigit()):
            raise ActError(HTTPStatus.LENGTH_REQUIRED, "length_required", "Send a Content-Length header.")
        if int(length) > MAX_BODY:
            raise ActError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "too_large", f"Requests can be at most {MAX_BODY} bytes.")
        try:
            data = json.loads(self.rfile.read(int(length)).decode("utf-8"))
        except (ValueError, RecursionError):  # not UTF-8, not JSON, or nested too deeply
            raise ActError(HTTPStatus.BAD_REQUEST, "bad_json", "The request body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise ActError(HTTPStatus.BAD_REQUEST, "bad_json", "The request body must be a JSON object.")
        unknown = sorted(set(data) - set(LIMITS))
        if unknown:
            raise ActError(HTTPStatus.BAD_REQUEST, "invalid_arguments", f"Unknown field(s): {', '.join(unknown)}.")
        for key in ("person", "text"):
            if key not in data:
                raise ActError(HTTPStatus.BAD_REQUEST, "invalid_arguments", f"{key} is required.")
        return data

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
    request_queue_size = 64  # several pages, their event streams and people posting at once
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

    While a live run is attached, you (in the page, or with ``studio.act()``) can post, send direct messages and
    send email as any of the run's people. The agent sees it like any other inbound message.
    """

    def __init__(self, data: dict[str, Any], *, port: int = 0, host: str = "127.0.0.1"):
        self.feed = Feed(data)
        self.run: Run | None = None
        self.on_act: list[Callable[[Action], None]] = []  # called after each successful act(), under the run's lock
        self._token = secrets.token_urlsafe(32)  # embedded in the page; /api/act requires it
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

    # -- joining as a person ---------------------------------------------------------
    @property
    def composable(self) -> bool:
        """Whether people can act from Studio: a live run is attached and the server is open."""
        return self.run is not None and not self._closed.is_set()

    def act(
        self,
        person: str,
        text: str,
        *,
        component: str | None = None,
        channel: str | None = None,
        to: str | None = None,
        subject: str | None = None,
    ) -> Any:
        """Act as one of the run's people, exactly as a simulated person would, and return the tool's result.

        - ``studio.act("priya", "Approved", channel="Support/refunds")`` posts in a chat channel.
        - ``studio.act("priya", "Can you check order 1042?", to="agent")`` sends a direct message.
        - ``studio.act("dana", "Any news?", to="support@acme.test", subject="Order 1042")`` sends an email.

        ``component`` names the chat or email component; by default the run's first one of the right kind (email
        when ``subject`` is given). The call goes through the component's tools as ``human:<handle>`` under the run's
        lock, so it lands in the action log as that person's action and other people's triggers fire on it.
        Raises ``ActError`` for bad input and ``ToolError`` if the component refuses (that one is logged).
        """
        return self._act(person, text, component=component, channel=channel, to=to, subject=subject)[0]

    def _act(self, person: Any, text: Any, component: Any = None, channel: Any = None, to: Any = None,
             subject: Any = None) -> tuple[Any, int | None]:
        from ..humans import Ctx

        run = self.run
        if run is None or not self.composable:
            raise ActError(HTTPStatus.FORBIDDEN, "not_live", "Studio can only post into a live run, not a saved one.")
        fields = {"person": person, "text": text, "component": component, "channel": channel, "to": to,
                  "subject": subject}
        for key, value in fields.items():
            if value is None:
                continue
            if not isinstance(value, str):
                raise ActError(HTTPStatus.BAD_REQUEST, "invalid_arguments", f"{key} must be a string.")
            if len(value) > LIMITS[key]:
                raise ActError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "too_large",
                               f"{key} can be at most {LIMITS[key]} characters.")
        if not isinstance(text, str) or not text.strip():
            raise ActError(HTTPStatus.BAD_REQUEST, "empty_message", "Write something to send.")
        handle = str(person or "").strip().lstrip("@").lower()
        human = run.humans.get(handle)
        if human is None:
            known = ", ".join(sorted(run.humans)) or "nobody"
            raise ActError(HTTPStatus.BAD_REQUEST, "unknown_person",
                           f"{person!r} isn't one of this run's people ({known}). Studio can't act as the agent.")
        if component is None:
            wanted = "email" if subject is not None else "chat"
            component = next((n for n, c in run.components.items() if getattr(c, "kind", "") == wanted), None)
            if component is None:
                raise ActError(HTTPStatus.BAD_REQUEST, "unknown_component", f"This run has no {wanted} component.")
        comp = run.components.get(component)
        kind = getattr(comp, "kind", "") if comp is not None else ""
        if comp is None or kind not in COMPOSE_KINDS:
            names = ", ".join(n for n, c in run.components.items() if getattr(c, "kind", "") in COMPOSE_KINDS)
            raise ActError(HTTPStatus.BAD_REQUEST, "unknown_component",
                           f"{component!r} isn't a chat or email component of this run ({names or 'there are none'}).")
        if kind == "chat":
            if subject is not None or (channel is None) == (to is None):
                raise ActError(HTTPStatus.BAD_REQUEST, "invalid_arguments",
                               "In chat, give either a channel or a person to message (to), and no subject.")
            tool, args = (("post_message", {"channel": channel, "text": text}) if channel is not None
                          else ("send_dm", {"to": to, "text": text}))
        else:
            if channel is not None or not (to or "").strip():
                raise ActError(HTTPStatus.BAD_REQUEST, "invalid_arguments", "An email needs a to address, and no channel.")
            tool, args = "send_email", {"to": to, "subject": subject or "", "body": text}
        with run_lock(run):
            if not getattr(run, "_started", False):
                raise ActError(HTTPStatus.CONFLICT, "not_started", "The run hasn't started yet.")
            before = len(run.log)
            result = Ctx(human, run, None).call(component, tool, **args)  # the path ctx.post/send_dm/send_email use
            mine = next((a for a in run.log[before:] if a.actor == human.actor and a.component == component), None)
            if mine is not None:
                for fn in list(self.on_act):
                    try:
                        fn(mine)
                    except Exception:  # a broken hook must not fail the person's message
                        pass
        return result, mine.seq if mine is not None else None

    def _page_data(self) -> dict[str, Any]:
        """The run so far for the page, plus what the compose box needs on a live run."""
        data = self.feed.snapshot()
        if self.composable:
            data["compose"] = self._compose_info()
        return data

    def _compose_info(self) -> dict[str, Any]:
        from ..components.chat import Channel, Chat
        from ..components.email import Email
        from ..humans import Live
        from ..sdk import State

        run = self.run
        assert run is not None
        comps: dict[str, Any] = {}
        with run_lock(run):
            people = [{"handle": h, "name": x.name, "email": x.email, "live": isinstance(x.behaviour, Live)}
                      for h, x in run.humans.items()]
            for name, c in run.components.items():
                kind = getattr(c, "kind", "")
                if kind not in COMPOSE_KINDS:
                    continue
                eng = getattr(c, "engine", c)
                info: dict[str, Any] = {"kind": kind}
                if isinstance(eng, Chat) and eng._store is not None:
                    info["channels"] = {ch.id: list(ch.members) for ch in State(eng, "system").all(Channel)}
                if isinstance(eng, Email):
                    info["address"] = eng.address
                comps[name] = info
        people.sort(key=lambda p: not p["live"])  # people only you play come first
        return {"token": self._token, "people": people, "components": comps,
                "limits": {"text": LIMITS["text"], "subject": LIMITS["subject"]}}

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
