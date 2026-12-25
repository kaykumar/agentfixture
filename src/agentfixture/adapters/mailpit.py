"""Mailpit: a real SMTP server and mailbox for the agent, with the same tools as the virtual ``Email``.

Each run starts its own Mailpit (the ``axllent/mailpit`` container, or a local ``mailpit`` binary with
``binary="mailpit"``). Mail is sent over SMTP with the standard library and read back through
Mailpit's REST API (``/api/v1/messages``, ``/api/v1/message/{ID}``), so agent code that sends mail
itself (``SMTP_HOST``/``SMTP_PORT`` from ``run.environ()``) lands in the same mailboxes.

Snapshots are the list of message ids; ``restore()`` deletes every message that arrived since.

With ``record=True`` (the default) agent code gets the addresses of recording proxies, so mail it sends over
SMTP (``email.smtp.send``, with sender, recipients and subject) and its calls to Mailpit's API are in the
action log too.
"""

from __future__ import annotations

import json
import smtplib
import time
import urllib.error
import urllib.request
import uuid
import warnings
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any, Iterable, Mapping, Sequence

from ..recorder import Recorder, summaries
from ..sdk import Component, State, ToolError, tool
from ..spec import Action
from .runtime import Container, Process, Service, ServiceError

_PAGE = 500


class Mailpit(Component):
    """Email through a Mailpit server: read your inbox, read messages and send email over SMTP."""

    kind = "email"
    view_kind = "inbox"
    mode = "emulator"
    resources = []

    def __init__(self, address: str = "agent@example.test", *, name: str = "email", image: str = "axllent/mailpit:v1.35.1",
                 mailboxes: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
                 inbox: Iterable[Mapping[str, Any]] = (), binary: str | Sequence[str] | None = None,
                 timeout: float = 60.0, docker: str = "docker", record: bool = True, **kw: Any):
        super().__init__(name, **kw)
        self.address = address.lower()
        self.record = record  # log what agent code sends over SMTP and asks Mailpit's API, through recording proxies
        self.image = image
        self.binary = [binary] if isinstance(binary, str) else (list(binary) if binary else None)
        self.timeout = timeout
        self.docker = docker
        seeds: list[dict[str, Any]] = [{"to": self.address, **m} for m in inbox]
        for box, msgs in (mailboxes or {}).items():
            seeds += [{**m, "to": box} for m in msgs]
        for m in seeds:
            if "sender" not in m:
                raise ValueError(f"Mailpit {self.name!r}: every seeded message needs a 'sender' ({m!r})")
        self.seeds = seeds
        self.examples = self.examples or [
            ("send_email", {"to": "someone@example.test", "subject": "Hello", "body": "Hi there"}),
            ("list_sent", {}),
            ("list_inbox", {}),
        ]
        self._reset_handles()

    def _reset_handles(self) -> None:
        self._service: Service | None = None
        self._snap_ids: dict[str, list[str]] = {}
        self._at: dict[str, float] = {}  # Mailpit id -> simulated time, for mail sent through this component
        self._final: dict[str, Any] | None = None
        self._recorder: Recorder | None = None
        self._proxies: dict[str, Any] = {}

    def __deepcopy__(self, memo: dict[int, Any]) -> "Mailpit":
        import copy

        other = copy.copy(self)
        other._tools = dict(self._tools)
        other.examples = list(self.examples)
        other.seeds = [dict(m) for m in self.seeds]
        other._store = None
        other._ctx = None
        other._reset_handles()
        return other

    # -- lifecycle ---------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        super().provision(ctx)
        self._final = None
        if self.binary:
            self._service = Process(
                [*self.binary, "--smtp", "127.0.0.1:{smtp}", "--listen", "127.0.0.1:{http}", "--quiet",
                 "--disable-version-check", "--smtp-disable-rdns", "--max", "0"],
                ports=("smtp", "http"), wait="http", timeout=self.timeout)
        else:
            self._service = Container(
                self.image, {"smtp": 1025, "http": 8025}, wait="http", timeout=self.timeout, docker=self.docker,
                env={"MP_MAX_MESSAGES": "0", "MP_DISABLE_VERSION_CHECK": "true", "MP_SMTP_DISABLE_RDNS": "true",
                     "MP_QUIET": "true"},
                ready=lambda c: self._ready(c.ports["http"]))
        self._service.start()
        deadline = time.monotonic() + self.timeout
        while not self._ready(self._service.ports["http"]):
            if time.monotonic() > deadline:
                self.stop()
                raise ServiceError("Mailpit didn't become ready")
            time.sleep(0.1)
        s = State(self, "system")
        for m in self.seeds:
            self._send(s, sender=m["sender"].lower(), to=m["to"].lower(), subject=m.get("subject", ""),
                       body=m.get("body", ""))
        if self.record:
            ports = self._service.ports
            self._recorder = Recorder(ctx, self.name)
            self._proxies = {"smtp": self._recorder.smtp(("127.0.0.1", ports["smtp"])),
                             "http": self._recorder.http(f"http://127.0.0.1:{ports['http']}", "mailpit",
                                                         summaries.generic("mailpit"))}

    @staticmethod
    def _ready(port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=2) as r:
                return r.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def stop(self) -> None:
        """Keep a copy of the final mailboxes (for reports) and stop the server."""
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

    def environ(self) -> dict[str, str]:
        """``SMTP_HOST``/``SMTP_PORT`` for sending, ``MAILPIT_URL``/``MAILPIT_API_URL`` for reading (the recording
        proxies' addresses when ``record`` is on)."""
        if self._service is None:
            return {}
        smtp = self._proxies["smtp"].port if self._proxies else self._service.ports["smtp"]
        url = self._proxies["http"].url if self._proxies else f"http://127.0.0.1:{self._service.ports['http']}"
        return {"SMTP_HOST": "127.0.0.1", "SMTP_PORT": str(smtp),
                "MAILPIT_URL": url, "MAILPIT_API_URL": f"{url}/api/v1"}

    # -- Mailpit's REST API --------------------------------------------------
    def api(self, method: str, path: str, body: Any = None) -> Any:
        """Call Mailpit's REST API (``path`` like ``/api/v1/messages``) and return the decoded JSON."""
        if self._service is None:
            raise RuntimeError(f"Mailpit {self.name!r} isn't running; use it inside env.run()")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self._service.ports['http']}{path}", data=data,
                                     method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                text = r.read().decode()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise LookupError(path) from None
            raise ServiceError(f"Mailpit {method} {path} answered {e.code}: {e.read().decode()[:200]}") from None
        try:
            return json.loads(text)
        except ValueError:
            return text

    def messages(self) -> list[dict[str, Any]]:
        """Every message's summary, newest first (Mailpit's order)."""
        out: list[dict[str, Any]] = []
        while True:
            page = self.api("GET", f"/api/v1/messages?start={len(out)}&limit={_PAGE}")
            out += page.get("messages") or []
            if not page.get("messages") or len(out) >= page.get("total", 0):
                return out

    def message(self, mid: str) -> dict[str, Any]:
        try:
            return self.api("GET", f"/api/v1/message/{mid}")
        except LookupError:
            raise ToolError("not_found", f"No email {mid!r} in your mailbox.") from None

    def _in_reply_to(self, mid: str) -> str | None:
        headers = self.api("GET", f"/api/v1/message/{mid}/headers")
        values = headers.get("In-Reply-To") or []
        return values[0].strip().strip("<>") if values else None

    @staticmethod
    def _addrs(field: Any) -> list[str]:
        if isinstance(field, dict):
            field = [field]
        return [a["Address"].lower() for a in field or [] if a.get("Address")]

    def _recipients(self, m: Mapping[str, Any]) -> list[str]:
        return self._addrs(m.get("To")) + self._addrs(m.get("Cc")) + self._addrs(m.get("Bcc"))

    def _sent_at(self, s: State, m: Mapping[str, Any]) -> str:
        if m["ID"] in self._at:
            return s.time_of(self._at[m["ID"]])
        return str(m.get("Created") or m.get("Date") or "")[:16].replace("T", " ")

    def _out(self, s: State, m: Mapping[str, Any], full: bool = False) -> dict[str, Any]:
        out = {"id": m["ID"], "from": (self._addrs(m.get("From")) or [""])[0], "to": ", ".join(self._addrs(m.get("To"))),
               "subject": m.get("Subject", ""), "sent_at": self._sent_at(s, m)}
        cc = self._addrs(m.get("Cc"))
        if cc:
            out["cc"] = ", ".join(cc)
        if full:
            out["body"] = (m.get("Text") or "").replace("\r\n", "\n").rstrip("\n")
            reply_to = self._in_reply_to(m["ID"])
            if reply_to:
                found = next((x["ID"] for x in self.messages() if x.get("MessageID") == reply_to), None)
                out["in_reply_to"] = found or reply_to
        return out

    def address_of(self, s: State, handle: str | None = None) -> str:
        who = handle or s.who
        if who == "agent":
            return self.address
        person = s.people.get(who)
        return (person.email if person and person.email else f"{who}@example.test").lower()

    def _send(self, s: State, *, sender: str, to: str, subject: str, body: str,
              reply_to_message_id: str | None = None) -> dict[str, Any]:
        assert self._service is not None
        msg = EmailMessage()
        msg_id = f"{uuid.uuid4().hex}@agentfixture.test"
        msg["From"], msg["To"], msg["Subject"] = sender, to, subject
        msg["Message-ID"] = f"<{msg_id}>"
        msg["Date"] = format_datetime(s.time)
        if reply_to_message_id:
            msg["In-Reply-To"] = msg["References"] = f"<{reply_to_message_id}>"
        msg.set_content(body)
        with smtplib.SMTP("127.0.0.1", self._service.ports["smtp"], timeout=10,
                          local_hostname="agentfixture.test") as smtp:
            smtp.send_message(msg)
        deadline = time.monotonic() + 5
        while True:  # Mailpit stores the message just after it answers DATA
            page = self.api("GET", "/api/v1/messages?start=0&limit=50").get("messages") or []
            found = next((m for m in page if m.get("MessageID") == msg_id), None)
            if found is not None:
                self._at[found["ID"]] = s.now
                return found
            if time.monotonic() > deadline:
                raise ServiceError("Mailpit accepted the email but never listed it")
            time.sleep(0.05)

    # -- tools ---------------------------------------------------------------
    @tool
    def list_inbox(self, s: State, limit: int = 20) -> list[dict[str, Any]]:
        """List emails you have received, newest first (without bodies; use read_email)."""
        me = self.address_of(s)
        mails = [m for m in self.messages() if me in self._recipients(m)]
        return [self._out(s, m) for m in mails[: max(1, min(limit, 200))]]

    @tool
    def list_sent(self, s: State, limit: int = 20) -> list[dict[str, Any]]:
        """List emails you have sent, newest first."""
        me = self.address_of(s)
        mails = [m for m in self.messages() if me in self._addrs(m.get("From"))]
        return [self._out(s, m) for m in mails[: max(1, min(limit, 200))]]

    @tool
    def read_email(self, s: State, email_id: str) -> dict[str, Any]:
        """Read one email in full."""
        m = self.message(email_id)
        me = self.address_of(s)
        if me not in self._recipients(m) + self._addrs(m.get("From")) and s.who != "system":
            raise ToolError("not_found", f"No email {email_id!r} in your mailbox.")
        return self._out(s, m, full=True)

    @tool(mutating=True)
    def send_email(self, s: State, to: str, subject: str, body: str, in_reply_to: str | None = None) -> dict[str, Any]:
        """Send an email to one address."""
        to = to.strip().lower()
        if "@" not in to:
            raise ToolError("invalid_address", f"{to!r} is not an email address.")
        parent = self.message(in_reply_to).get("MessageID") if in_reply_to else None
        found = self._send(s, sender=self.address_of(s), to=to, subject=subject, body=body, reply_to_message_id=parent)
        out = self._out(s, found)
        s.emit("email.received", to=to, sender=out["from"], subject=subject, body=body, email_id=out["id"], author=s.who)
        return out

    # -- snapshots and inspection ---------------------------------------------
    def snapshot(self) -> str:
        sid = super().snapshot()
        self._snap_ids[sid] = [m["ID"] for m in self.messages()]
        return sid

    def restore(self, snapshot_id: str) -> None:
        super().restore(snapshot_id)
        keep = set(self._snap_ids[snapshot_id])
        current = [m["ID"] for m in self.messages()]
        extra = [i for i in current if i not in keep]
        if extra:
            self.api("DELETE", "/api/v1/messages", {"IDs": extra})
        missing = keep - set(current)
        if missing:
            warnings.warn(f"Mailpit {self.name!r}: {len(missing)} message(s) deleted since the snapshot can't be "
                          "brought back", stacklevel=2)

    def dump(self) -> dict[str, Any]:
        """Every message, oldest first, without Mailpit's ids or times so two runs compare equal."""
        if self._service is None:
            return dict(self._final or {})
        out = super().dump()
        summaries = list(reversed(self.messages()))
        index = {m.get("MessageID"): i for i, m in enumerate(summaries)}
        mails = []
        for m in summaries:
            full = self.api("GET", f"/api/v1/message/{m['ID']}")
            reply_to = self._in_reply_to(m["ID"])
            mails.append({"from": (self._addrs(full.get("From")) or [""])[0], "to": self._addrs(full.get("To")),
                          "cc": self._addrs(full.get("Cc")), "subject": full.get("Subject", ""),
                          "body": (full.get("Text") or "").replace("\r\n", "\n").rstrip("\n"),
                          "in_reply_to": index.get(reply_to, reply_to)})
        out["emails"] = mails
        return out

    def visible_to(self, handle: str) -> list[str]:
        s = State(self, "system")
        me = self.address_of(s, handle)
        lines = []
        for m in reversed(self.messages()):
            if me in self._recipients(m) + self._addrs(m.get("From")):
                full = self._out(s, self.message(m["ID"]), full=True)
                lines.append(f"[email {full['from']}→{full['to']}] {full['subject']}: {full['body']}")
        return lines

    def notify(self, action: Action, handle: str) -> str | None:
        if action.op != "send_email" or action.error or not isinstance(action.result, dict):
            return None
        s = State(self, "system")
        if self.address_of(s, handle) in action.result.get("to", "").split(", "):
            return f"New email from {action.result['from']}: {action.result['subject']}"
        return None

    def describe(self) -> list[str]:
        if self._service is None:
            mails = (self._final or {}).get("emails", [])
            return [f"{m['from']} → {', '.join(m['to'])}: {m['subject']}" for m in mails] or ["(no email)"]
        return [f"{(self._addrs(m.get('From')) or [''])[0]} → {', '.join(self._addrs(m.get('To')))}: {m.get('Subject', '')}"
                for m in reversed(self.messages())] or ["(no email)"]
