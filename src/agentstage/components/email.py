"""Email: everyone has a mailbox; the agent's address is configurable."""

from __future__ import annotations

from typing import Any, Iterable

from ..sdk import Component, Resource, State, ToolError, tool
from ..spec import Action


class Mail(Resource):
    __table__ = "emails"
    __prefix__ = "mail"
    sender: str
    to: str
    subject: str
    body: str
    at: float = 0.0
    in_reply_to: str | None = None


class Email(Component):
    """Email: read your inbox, read messages and send email."""

    kind = "email"
    view_kind = "inbox"
    resources = [Mail]

    def __init__(self, address: str = "agent@example.test", *, name: str = "email", inbox: Iterable[dict[str, Any]] = (), **kw: Any):
        super().__init__(name, **kw)
        self.address = address.lower()
        self.inbox = list(inbox)
        self.examples = self.examples or [
            ("send_email", {"to": "someone@example.test", "subject": "Hello", "body": "Hi there"}),
            ("list_sent", {}),
            ("list_inbox", {}),
        ]

    def setup(self, s: State) -> None:
        for m in self.inbox:
            s.add(Mail(sender=m["sender"], to=m.get("to", self.address), subject=m.get("subject", ""),
                       body=m.get("body", ""), at=0.0))

    def address_of(self, s: State, handle: str | None = None) -> str:
        who = handle or s.who
        if who == "agent":
            return self.address
        person = s.people.get(who)
        return (person.email if person and person.email else f"{who}@example.test").lower()

    def _out(self, s: State, m: Mail, full: bool = False) -> dict[str, Any]:
        out = {"id": m.id, "from": m.sender, "to": m.to, "subject": m.subject, "sent_at": s.time_of(m.at)}
        if full:
            out["body"] = m.body
            if m.in_reply_to:
                out["in_reply_to"] = m.in_reply_to
        return out

    @tool
    def list_inbox(self, s: State, limit: int = 20) -> list[dict[str, Any]]:
        """List emails you have received, newest first (without bodies; use read_email)."""
        me = self.address_of(s)
        mails = [m for m in s.all(Mail) if m.to == me]
        return [self._out(s, m) for m in reversed(mails[-max(1, min(limit, 200)):])]

    @tool
    def list_sent(self, s: State, limit: int = 20) -> list[dict[str, Any]]:
        """List emails you have sent, newest first."""
        me = self.address_of(s)
        mails = [m for m in s.all(Mail) if m.sender == me]
        return [self._out(s, m) for m in reversed(mails[-max(1, min(limit, 200)):])]

    @tool
    def read_email(self, s: State, email_id: str) -> dict[str, Any]:
        """Read one email in full."""
        m = s.require(Mail, email_id)
        me = self.address_of(s)
        if me not in (m.to, m.sender) and s.who != "system":
            raise ToolError("not_found", f"No email {email_id!r} in your mailbox.")
        return self._out(s, m, full=True)

    @tool(mutating=True)
    def send_email(self, s: State, to: str, subject: str, body: str, in_reply_to: str | None = None) -> dict[str, Any]:
        """Send an email to one address."""
        to = to.strip().lower()
        if "@" not in to:
            raise ToolError("invalid_address", f"{to!r} is not an email address.")
        m = s.add(Mail(sender=self.address_of(s), to=to, subject=subject, body=body, at=s.now, in_reply_to=in_reply_to))
        s.emit("email.received", to=to, sender=m.sender, subject=subject, body=body, email_id=m.id, author=s.who)
        return self._out(s, m)

    def visible_to(self, handle: str) -> list[str]:
        s = State(self, "system")
        me = self.address_of(s, handle)
        return [f"[email {m.sender}→{m.to}] {m.subject}: {m.body}" for m in s.all(Mail) if me in (m.to, m.sender)]

    def notify(self, action: Action, handle: str) -> str | None:
        if action.op != "send_email" or action.error or not isinstance(action.result, dict):
            return None
        s = State(self, "system")
        if action.result.get("to") == self.address_of(s, handle):
            return f"New email from {action.result['from']}: {action.result['subject']}"
        return None

    def describe(self) -> list[str]:
        mails = State(self, "system").all(Mail)
        return [f"{m.sender} → {m.to}: {m.subject}" for m in mails] or ["(no email)"]
