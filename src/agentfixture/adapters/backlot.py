"""Backlot: one local server compatible with Slack, Gmail, Google Drive, Microsoft Teams, GitHub, Jira,
Confluence, Notion, Linear, HubSpot, Fireflies and S3 APIs (https://github.com/brekkylab/backlot, Apache-2.0).

Each run starts its own ``backlot serve`` (installed with ``pip install backlot``, Python 3.11+) over a
corpus: Backlot's bundled one, a JSONL file, or a list of records. Agent code reaches it through the
base URLs in ``run.environ()`` and the official vendor SDKs. Agents that use tools get a generic
``call_api`` tool, and MCP agents can run Backlot's own MCP server (``mcp_command()``).

Backlot keeps every write in an in-memory overlay over a read-only corpus. ``GET /_meta/overlay``
reports the writes (this component's state) and ``POST /_meta/overlay/reset`` drops them, which is
how ``restore()`` works.

With ``record=True`` (the default) the URLs in ``run.environ()`` point at a recording proxy, so what agent code
asks the SDKs for is in the action log too (``backlot.slack.chat.postMessage``, ``backlot.github.POST /repos/...``).
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..recorder import Recorder, summaries
from ..sdk import Component, State, ToolError, tool
from .runtime import Container, Process, Service, ServiceError

# Service -> path prefix of its API on the Backlot server (from Backlot's README).
SERVICES: dict[str, str] = {
    "slack": "/slack/api", "gmail": "/gmail/v1", "drive": "/drive/v3", "docs": "/docs/v1", "sheets": "/sheets/v4",
    "slides": "/slides/v1", "teams": "/msgraph/v1.0", "github": "/github", "jira": "/atlassian/rest/api",
    "confluence": "/atlassian/wiki/rest/api", "notion": "/notion/v1", "linear": "/linear/graphql",
    "hubspot": "/hubspot", "fireflies": "/fireflies/graphql", "s3": "/s3",
}

# Environment variable -> the base URL an official SDK takes (from Backlot's examples/using-official-sdk).
ENV_URLS: dict[str, str] = {
    "BACKLOT_SLACK_URL": "/slack/api/",            # slack_sdk WebClient(base_url=...)
    "BACKLOT_GMAIL_URL": "",                       # googleapiclient ClientOptions(api_endpoint=...)
    "BACKLOT_DRIVE_URL": "/drive/v3",
    "BACKLOT_DOCS_URL": "/docs",
    "BACKLOT_SHEETS_URL": "/sheets",
    "BACKLOT_TEAMS_URL": "/msgraph/v1.0",          # Microsoft Graph request adapter base_url
    "BACKLOT_GITHUB_URL": "/github",               # PyGithub Github(base_url=...)
    "BACKLOT_JIRA_URL": "/atlassian",              # atlassian-python-api Jira(url=...)
    "BACKLOT_CONFLUENCE_URL": "/atlassian/wiki",
    "BACKLOT_NOTION_URL": "/notion",               # notion_client Client(base_url=...)
    "BACKLOT_HUBSPOT_URL": "/hubspot",             # hubspot HubSpot(host=...)
    "BACKLOT_LINEAR_URL": "/linear/graphql",
    "BACKLOT_FIREFLIES_URL": "/fireflies/graphql",
    "BACKLOT_S3_URL": "/s3",                       # boto3 client("s3", endpoint_url=...)
}

_QUIET_ENV = {"BACKLOT_TELEMETRY": "0", "DO_NOT_TRACK": "1"}  # Backlot sends usage telemetry unless told not to
_CONTAINER_CORPUS_LIMIT = 100_000
_imported: dict[str, str] = {}  # corpus key -> data dir already imported in this process (the corpus is read-only)


@atexit.register
def _cleanup_data_dirs() -> None:
    for d in _imported.values():
        shutil.rmtree(d, ignore_errors=True)
    _imported.clear()


class Backlot(Component):
    """SaaS APIs compatible with Slack, Gmail, Drive, Teams, GitHub, Jira, Notion and more, served by Backlot."""

    kind = "saas"
    view_kind = "table"
    mode = "emulator"
    resources = []

    def __init__(self, corpus: str | os.PathLike[str] | Iterable[Mapping[str, Any]] | None = None, *,
                 name: str = "backlot", binary: str | Sequence[str] | None = None, image: str | None = None,
                 admin_token: str = "ae_fake_backlot_admin", timeout: float = 60.0, docker: str = "docker",
                 record: bool = True, **kw: Any):
        super().__init__(name, **kw)
        self.record = record  # log what agent code asks the SDKs for, through a recording proxy
        if corpus is None or isinstance(corpus, (str, os.PathLike)):
            self.corpus: str | list[dict[str, Any]] | None = None if corpus is None else str(corpus)
        else:
            self.corpus = [dict(r) for r in corpus]
        self.binary = [binary] if isinstance(binary, str) else (list(binary) if binary else None)
        self.image = image
        self.admin_token = admin_token
        self.timeout = timeout
        self.docker = docker
        self.examples = self.examples or [("list_users", {}), ("changes", {})]
        self._reset_handles()

    def _reset_handles(self) -> None:
        self._service: Service | None = None
        self._writes: list[dict[str, Any]] = []  # call_api requests that wrote, for replay after a reset
        self._snaps: dict[str, tuple[int, dict[str, int]]] = {}
        self._users: list[dict[str, Any]] | None = None
        self._final: dict[str, Any] | None = None
        self._last_wrote: bool | None = None
        self._recorder: Recorder | None = None
        self._proxy: Any = None

    def __deepcopy__(self, memo: dict[int, Any]) -> "Backlot":
        import copy

        other = copy.copy(self)
        other._tools = dict(self._tools)
        other.examples = list(self.examples)
        other._store = None
        other._ctx = None
        other._reset_handles()
        return other

    # -- lifecycle ---------------------------------------------------------
    def _binary(self) -> list[str] | None:
        if self.binary:
            return self.binary
        found = shutil.which("backlot")
        return [found] if found else None

    def _env(self) -> dict[str, str]:
        return {"BACKLOT_ADMIN_TOKEN": self.admin_token, **_QUIET_ENV}

    def _corpus_jsonl(self) -> str:
        assert isinstance(self.corpus, list)
        return "".join(json.dumps(r, sort_keys=True) + "\n" for r in self.corpus)

    def _data_dir(self, binary: list[str]) -> str:
        """Import the corpus once per process; serving never writes to it, so runs can share the result."""
        if isinstance(self.corpus, list):
            text = self._corpus_jsonl()
            key = "records:" + hashlib.sha256(text.encode()).hexdigest()
        else:
            text = None
            key = "path:" + (str(Path(self.corpus).resolve()) if self.corpus else "--bundled")
        key = f"{' '.join(binary)}|{key}"
        if key in _imported:
            return _imported[key]
        data_dir = tempfile.mkdtemp(prefix="agentfixture-backlot-")
        source = ["--bundled"]
        if text is not None:
            Path(data_dir, "corpus.jsonl").write_text(text)
            source = [str(Path(data_dir, "corpus.jsonl"))]
        elif self.corpus:
            source = [self.corpus]
        try:
            r = subprocess.run([*binary, "import", *source, "--data-dir", data_dir], capture_output=True, text=True,
                               timeout=600, env={**os.environ, **self._env()})
        except (OSError, subprocess.TimeoutExpired) as e:
            shutil.rmtree(data_dir, ignore_errors=True)
            raise ServiceError(f"Couldn't run 'backlot import': {e}") from None
        if r.returncode != 0:
            shutil.rmtree(data_dir, ignore_errors=True)
            raise ServiceError(f"backlot import failed: {(r.stderr or r.stdout).strip()[-500:]}")
        _imported[key] = data_dir
        return data_dir

    def _container_command(self) -> tuple[list[str], dict[str, str]]:
        serve = "backlot serve --host 0.0.0.0 --port 8000 --disable-telemetry --log-level warning"
        if self.corpus is None:
            return serve.split(), {}
        if isinstance(self.corpus, list):
            text = self._corpus_jsonl()
        elif Path(self.corpus).is_file() and not self.corpus.endswith(".gz"):
            text = Path(self.corpus).read_text()
        else:
            raise ServiceError("In a container, Backlot's corpus must be a list of records or a .jsonl file. "
                               "Install Backlot (pip install backlot) to serve other corpora.")
        if len(text) > _CONTAINER_CORPUS_LIMIT:
            raise ServiceError(f"The corpus is over {_CONTAINER_CORPUS_LIMIT // 1000} kB, too big to pass to a "
                               "container. Install Backlot (pip install backlot) to serve it locally.")
        script = ('printf "%s" "$AF_BACKLOT_CORPUS" > /tmp/corpus.jsonl && '
                  "backlot import /tmp/corpus.jsonl --data-dir /tmp/af-data && "
                  f"exec {serve} --data-dir /tmp/af-data")
        return ["sh", "-c", script], {"AF_BACKLOT_CORPUS": text}

    def provision(self, ctx: Any) -> None:
        super().provision(ctx)
        self._final = None
        binary = self._binary()
        if binary is not None:
            data_dir = self._data_dir(binary)
            self._service = Process(
                [*binary, "serve", "--host", "127.0.0.1", "--port", "{port}", "--data-dir", data_dir,
                 "--disable-telemetry", "--log-level", "warning"],
                env=self._env(), timeout=self.timeout)
        elif self.image:
            command, extra = self._container_command()
            self._service = Container(self.image, {"port": 8000}, env={**self._env(), **extra}, command=command,
                                      timeout=self.timeout, docker=self.docker,
                                      ready=lambda c: self._healthy(c.ports["port"]))
        else:
            raise ServiceError("Backlot isn't installed. Install it with `pip install backlot` (Python 3.11+), "
                               "or pass image= with an image built from Backlot's Dockerfile.")
        self._service.start()
        deadline = time.monotonic() + self.timeout
        while not self._healthy(self._service.ports["port"]):
            if time.monotonic() > deadline:
                self.stop()
                raise ServiceError("Backlot didn't become healthy")
            time.sleep(0.1)
        if self.record:
            self._recorder = Recorder(ctx, self.name)
            self._proxy = self._recorder.http(self.base_url, "backlot", summaries.backlot(SERVICES))

    @staticmethod
    def _healthy(port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                return r.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def stop(self) -> None:
        """Keep a copy of the final writes (for reports) and stop the server."""
        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None
        if self._service is not None:
            if self._service.running:
                try:
                    self._final = self.dump()
                except (OSError, ServiceError):
                    self._final = None
            final = self._final
            self._service.stop()
            self._reset_handles()
            self._final = final

    @property
    def base_url(self) -> str:
        if self._service is None:
            raise RuntimeError(f"Backlot {self.name!r} isn't running; use it inside env.run()")
        return f"http://127.0.0.1:{self._service.ports['port']}"

    def environ(self) -> dict[str, str]:
        """``BACKLOT_URL``, ``BACKLOT_TOKEN`` (the admin token) and a ``BACKLOT_<SERVICE>_URL`` per SDK (through the
        recording proxy when ``record`` is on)."""
        if self._service is None:
            return {}
        base = self._proxy.url if self._proxy is not None else self.base_url
        return {"BACKLOT_URL": base, "BACKLOT_TOKEN": self.admin_token, **{k: base + p for k, p in ENV_URLS.items()}}

    def mcp_command(self, user: str | None = None, sources: Iterable[str] = ()) -> list[str]:
        """The command that serves this run's Backlot as MCP tools over stdio (needs ``pip install 'backlot[mcp]'``).

        Give it to an MCP client, e.g. ``claude mcp add backlot -- <command>``. ``user`` answers as that person.
        With ``record`` on it goes through the recording proxy, so its requests are in the action log.
        """
        url = self._proxy.url if self._proxy is not None else self.base_url
        argv = [*(self._binary() or ["backlot"]), "mcp", "--url", url]
        for s in sources:
            argv += ["--source", s]
        return argv + (["--user", user] if user else [])

    # -- HTTP ------------------------------------------------------------------
    def http(self, method: str, path: str, *, query: Mapping[str, Any] | None = None, body: Any = None,
             form: Mapping[str, Any] | None = None, headers: Mapping[str, str] | None = None) -> tuple[int, Any]:
        """Send a request to the Backlot server; returns (status, decoded JSON or text)."""
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query, doseq=True) if query else "")
        h = dict(headers or {})
        data = None
        if form is not None:
            data, h["Content-Type"] = urllib.parse.urlencode(form, doseq=True).encode(), "application/x-www-form-urlencoded"
        elif body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(url, data=data, method=method.upper(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (OSError, urllib.error.URLError) as e:
            raise ServiceError(f"Backlot didn't answer {method} {path}: {e}") from None
        text = raw.decode(errors="replace")
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text

    def overlay(self) -> dict[str, list[Any]]:
        """What has been written since the corpus was loaded, by overlay table (empty tables left out)."""
        status, data = self.http("GET", "/_meta/overlay")
        if status != 200 or not isinstance(data, dict):
            raise ServiceError(f"Backlot's /_meta/overlay answered {status}")
        return {k: v for k, v in data.items() if v}

    def reset(self) -> None:
        """Drop every write, back to the corpus as loaded."""
        status, data = self.http("POST", "/_meta/overlay/reset", headers={"Authorization": f"Bearer {self.admin_token}"})
        if status != 200:
            raise ServiceError(f"Backlot's overlay reset answered {status}: {data}")
        self._writes.clear()

    def users(self) -> list[dict[str, Any]]:
        """The corpus's people, with their tokens (from ``GET /_meta/users``)."""
        if self._users is None:
            status, data = self.http("GET", "/_meta/users")
            if status != 200 or not isinstance(data, dict):
                raise ServiceError(f"Backlot's /_meta/users answered {status}")
            self._users = list(data.get("users") or [])
        return self._users

    def token_for(self, email: str | None) -> str:
        """The token that acts as ``email`` (the admin token for None)."""
        if not email:
            return self.admin_token
        for u in self.users():
            if str(u.get("email", "")).lower() == email.lower():
                return str(u["token"])
        raise ToolError("unknown_user", f"No user {email!r} in the corpus. Use list_users.")

    def _send(self, req: Mapping[str, Any]) -> tuple[int, Any]:
        service = req["service"]
        token = self.token_for(req.get("as_user"))
        auth = token if service == "linear" else f"Bearer {token}"  # Linear takes a bare token
        rest = req["path"].strip().lstrip("/")
        path = SERVICES[service] + ("/" + rest if rest else "")
        return self.http(req["method"], path, query=req.get("query"), body=req.get("body"), form=req.get("form"),
                         headers={"Authorization": auth})

    def _record(self, op: str, args: dict[str, Any], result: Any, err: ToolError | None, mutating: bool, actor: str) -> Any:
        # call_api may read or write: it is logged as a change only if Backlot's overlay changed.
        if op == "call_api" and self._last_wrote is not None:
            mutating, self._last_wrote = self._last_wrote, None
        return super()._record(op, args, result, err, mutating, actor)

    # -- tools -----------------------------------------------------------------
    @tool
    def list_users(self, s: State) -> list[dict[str, Any]]:
        """List the people in the workspace (email, name and groups); call_api can act as any of them."""
        return [{"email": u.get("email"), "name": u.get("name"), "groups": u.get("groups", [])} for u in self.users()]

    @tool(mutating=True, risk="data")
    def call_api(self, s: State, service: str, path: str, method: str = "GET", query: dict[str, Any] | None = None,
                 body: dict[str, Any] | None = None, form: dict[str, Any] | None = None,
                 as_user: str | None = None) -> dict[str, Any]:
        """Call a SaaS API the way its official SDK would. service is one of slack, gmail, drive, docs, sheets,
        slides, teams, github, jira, confluence, notion, linear, hubspot, fireflies; path is relative to that
        API's base (e.g. slack "conversations.history", github "repos/acme/api/issues"). Send body as JSON or
        form as form fields. as_user acts as that person (an email from list_users), else as an admin.
        Returns the HTTP status and the response body."""
        service = service.lower()
        if service not in SERVICES:
            raise ToolError("unknown_service", f"No service {service!r}. Use one of: {', '.join(SERVICES)}.")
        if service == "s3":
            raise ToolError("unsupported", "S3 requests need SigV4 signing. Use boto3 with BACKLOT_S3_URL instead.")
        req = {"service": service, "path": path, "method": method.upper(), "query": query, "body": body,
               "form": form, "as_user": as_user}
        before = self.overlay()
        status, data = self._send(req)
        wrote = self.overlay() != before
        if wrote:
            self._writes.append(req)
        self._last_wrote = wrote
        return {"status": status, "body": data}

    @tool
    def changes(self, s: State) -> dict[str, list[Any]]:
        """Show everything written so far (messages posted, files changed...), by Backlot table."""
        return self.overlay()

    # -- snapshots and inspection ----------------------------------------------
    def snapshot(self) -> str:
        sid = super().snapshot()
        self._snaps[sid] = (len(self._writes), {k: len(v) for k, v in self.overlay().items()})
        return sid

    def restore(self, snapshot_id: str) -> None:
        """Reset Backlot's overlay, then replay the writes call_api made before the snapshot."""
        super().restore(snapshot_id)
        n, counts = self._snaps[snapshot_id]
        replay = self._writes[:n]
        self.reset()
        for req in replay:
            self._send(req)
            self._writes.append(req)
        if {k: len(v) for k, v in self.overlay().items()} != counts:
            warnings.warn(f"Backlot {self.name!r}: writes made outside call_api before the snapshot can't be "
                          "replayed, so restore() brought back only the ones call_api made", stacklevel=2)

    def dump(self) -> dict[str, Any]:
        if self._service is None:
            return dict(self._final or {})
        return {**super().dump(), "overlay": self.overlay()}

    def describe(self) -> list[str]:
        written = self.overlay() if self._service is not None else (self._final or {}).get("overlay", {})
        return [f"{table}: {len(rows)} written" for table, rows in written.items()] or ["(no writes)"]

