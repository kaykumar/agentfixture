"""Team chat: channels, @mentions and direct messages. ``Teams`` and ``Slack`` are flavours of it."""

from __future__ import annotations

import re
from typing import Any, Iterable

from ..sdk import Component, Resource, State, ToolError, tool
from ..spec import Action

_MENTION = re.compile(r"@([A-Za-z][\w.-]*)")


class Channel(Resource):
    __table__ = "channels"
    __prefix__ = "ch"
    members: list[str] = []
    topic: str = ""


class Message(Resource):
    __table__ = "messages"
    __prefix__ = "msg"
    channel: str | None = None  # None for a direct message
    to: str | None = None  # recipient of a direct message
    author: str
    text: str
    mentions: list[str] = []
    at: float = 0.0
    reply_to: str | None = None  # the channel message this one answers, if any


class Chat(Component):
    """Team chat with channels, @mentions and direct messages."""

    kind = "chat"
    view_kind = "chat"
    resources = [Channel, Message]

    def __init__(
        self,
        channels: Iterable[str] = ("general",),
        *,
        name: str = "chat",
        members: dict[str, list[str]] | None = None,
        history: Iterable[dict[str, Any]] = (),
        **kw: Any,
    ):
        super().__init__(name, **kw)
        self.channel_names = [c.lstrip("#") for c in channels]
        self.members = {k.lstrip("#"): [m.lower() for m in v] for k, v in (members or {}).items()}
        self.history = list(history)
        first = self.channel_names[0] if self.channel_names else "general"
        self.examples = self.examples or [
            ("list_channels", {}),
            ("post_message", {"channel": first, "text": "Hello team"}),
            ("read_channel", {"channel": first}),
            ("list_people", {}),
        ]

    # -- setup ---------------------------------------------------------------
    def setup(self, s: State) -> None:
        everyone = list(s.people) or ["agent"]
        for ch in self.channel_names:
            s.add(Channel(id=ch, members=self.members.get(ch, everyone)))
        for m in self.history:
            text = m["text"]
            s.add(Message(channel=m.get("channel", self.channel_names[0]), author=m.get("author", "system"),
                          text=text, mentions=self._mentions(text, s), at=0.0))

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def _mentions(text: str, s: State) -> list[str]:
        found = []
        for m in _MENTION.findall(text):
            h = m.lower().rstrip(".")
            if h in s.people and h not in found:
                found.append(h)
        return found

    def _channel(self, s: State, channel: str) -> Channel:
        ch = s.get(Channel, channel.lstrip("#"))
        if ch is None:
            raise ToolError("channel_not_found", f"No channel {channel!r}. Use list_channels to see your channels.")
        if s.who not in ch.members and s.who != "system":
            raise ToolError("not_a_member", f"You are not a member of {ch.id!r}.")
        return ch

    def _out(self, s: State, m: Message) -> dict[str, Any]:
        person = s.people.get(m.author)
        out: dict[str, Any] = {"id": m.id, "author": m.author, "author_name": person.name if person else m.author,
                               "text": m.text, "sent_at": s.time_of(m.at)}
        if m.channel:
            out["channel"] = m.channel
        else:
            out["to"] = m.to
        if m.reply_to:
            out["reply_to"] = m.reply_to
        return out

    def _post(self, s: State, ch: Channel, text: str, reply_to: str | None = None) -> dict[str, Any]:
        """Add a channel message by ``s.who`` and emit ``chat.message``. Engines that thread pass ``reply_to``."""
        if not text.strip():
            raise ToolError("empty_message", "Message text can't be empty.")
        mentions = self._mentions(text, s)
        msg = s.add(Message(channel=ch.id, author=s.who, text=text, mentions=mentions, at=s.now, reply_to=reply_to))
        extra = {"reply_to": reply_to} if reply_to else {}
        s.emit("chat.message", channel=ch.id, author=s.who, text=text, mentions=mentions, message_id=msg.id, **extra)
        return self._out(s, msg)

    # -- tools -----------------------------------------------------------------
    @tool
    def list_channels(self, s: State) -> list[dict[str, Any]]:
        """List the channels you are a member of, with their members."""
        msgs = s.all(Message)
        return [
            {"channel": c.id, "members": c.members, "topic": c.topic,
             "messages": sum(1 for m in msgs if m.channel == c.id)}
            for c in s.all(Channel) if s.who in c.members
        ]

    @tool
    def read_channel(self, s: State, channel: str, limit: int = 20) -> list[dict[str, Any]]:
        """Read the most recent messages in a channel, oldest first."""
        ch = self._channel(s, channel)
        msgs = [m for m in s.all(Message) if m.channel == ch.id]
        return [self._out(s, m) for m in msgs[-max(1, min(limit, 200)):]]

    @tool(mutating=True)
    def post_message(self, s: State, channel: str, text: str) -> dict[str, Any]:
        """Post a message to a channel. Mention people with @handle to notify them (see list_people)."""
        return self._post(s, self._channel(s, channel), text)

    @tool(mutating=True)
    def send_dm(self, s: State, to: str, text: str) -> dict[str, Any]:
        """Send a direct message to one person, by handle (see list_people)."""
        handle = to.lstrip("@").lower()
        if handle not in s.people:
            raise ToolError("unknown_person", f"Nobody has the handle {to!r}. Use list_people.")
        if handle == s.who:
            raise ToolError("invalid_recipient", "You can't message yourself.")
        msg = s.add(Message(to=handle, author=s.who, text=text, mentions=[handle], at=s.now))
        s.emit("chat.dm", to=handle, author=s.who, text=text, message_id=msg.id)
        return self._out(s, msg)

    @tool
    def read_dms(self, s: State, with_person: str, limit: int = 20) -> list[dict[str, Any]]:
        """Read your direct-message conversation with one person, oldest first."""
        other = with_person.lstrip("@").lower()
        me = s.who
        msgs = [m for m in s.all(Message) if m.channel is None and {m.author, m.to} == {me, other}]
        return [self._out(s, m) for m in msgs[-max(1, min(limit, 200)):]]

    @tool
    def list_people(self, s: State) -> list[dict[str, Any]]:
        """List everyone in the workspace with their handle, name and role."""
        return [{"handle": p.handle, "name": p.name, "role": p.role} for p in s.people.values()]

    # -- hooks -----------------------------------------------------------------
    def visible_to(self, handle: str) -> list[str]:
        s = State(self, "system")
        channels = {c.id for c in s.all(Channel) if handle in c.members}
        lines = []
        for m in s.all(Message):
            if m.channel in channels:
                lines.append(f"[{self.name} #{m.channel}] {m.author}: {m.text}")
            elif m.channel is None and handle in (m.author, m.to):
                lines.append(f"[{self.name} DM {m.author}→{m.to}] {m.text}")
        return lines

    def notify(self, action: Action, handle: str) -> str | None:
        if action.error or not isinstance(action.result, dict):
            return None
        r = action.result
        who = r.get("author_name", r.get("author"))
        if action.op == "post_message":
            s = State(self, "system")
            ch = s.get(Channel, r.get("channel", ""))
            if ch and handle in ch.members:
                return f"{who} posted in {self.name} #{r['channel']}: {r['text'][:120]}"
        if action.op == "send_dm" and r.get("to") == handle:
            return f"{who} sent you a direct message in {self.name}: {r['text'][:120]}"
        return None


    def describe(self) -> list[str]:
        s = State(self, "system")
        msgs = s.all(Message)
        lines = []
        for c in s.all(Channel):
            here = [m for m in msgs if m.channel == c.id]
            lines.append(f"#{c.id}  ({len(here)} message{'s' if len(here) != 1 else ''})")
            lines += [f"    {m.author}: {m.text}" for m in here]
        dms = [m for m in msgs if m.channel is None]
        if dms:
            lines.append(f"direct messages  ({len(dms)})")
            lines += [f"    {m.author} → {m.to}: {m.text}" for m in dms]
        return lines


class Teams(Chat):
    """Microsoft Teams-style chat: teams that contain channels, plus direct messages."""

    def __init__(self, teams: dict[str, Iterable[str]] | None = None, *, name: str = "teams", **kw: Any):
        teams = teams or {"General": ["general"]}
        channels = [f"{team}/{ch.lstrip('#')}" for team, chs in teams.items() for ch in chs]
        super().__init__(channels, name=name, **kw)


class Slack(Chat):
    """Slack-style chat: channels plus direct messages."""

    def __init__(self, channels: Iterable[str] = ("general",), *, name: str = "slack", **kw: Any):
        super().__init__(channels, name=name, **kw)
