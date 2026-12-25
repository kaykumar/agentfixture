"""Microsoft Teams-compatible chat tools on the ``Teams`` chat engine.

The tool schema in ``schemas/teams.tools.json`` is illustrative and hand-written in the style of a Microsoft
Teams (Microsoft Graph) MCP server. It isn't the official schema of any server, and this flavour isn't
affiliated with or endorsed by Microsoft. To copy a real server, capture its tools and point ``schema`` at
the file::

    agentfixture capture --command "<command that starts the server>" -o teams.tools.json
    agentfixture parity agentfixture.flavours.teams:teams_compatible --against teams.tools.json --exposed

The vendor-style tool names start with ``teams_``, so the schema is loaded with ``strip_prefix="teams_"`` and
the component is called ``teams``: the run then exposes ``teams_send_channel_message`` and friends.

Ids are the engine's: a team id is the team's name (``Support``), a channel id is the channel's name in its
team (``general``), and chat and user ids are handles (``dana``). A one-on-one chat's id is the other person's
handle. Results are the engine's, so messages name their channel as ``team/channel`` (``Support/general``).
Group chats, reactions, editing and deleting messages aren't offered: the engine doesn't have them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterable

from ..components.chat import Channel, Message, Teams
from ..sdk import State, ToolError, tool
from ..sdk.flavour import Flavour, ToolMap, flavour, from_mcp_schema
from ..spec import Action

SCHEMA = Path(__file__).parent / "schemas" / "teams.tools.json"


class TeamsEngine(Teams):
    """The ``Teams`` chat engine plus teams, team members, single messages, replies and a list of chats."""

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def _split(channel_id: str) -> tuple[str, str]:
        team, _, short = channel_id.partition("/")
        return team, short

    def _team(self, s: State, team: str) -> list[Channel]:
        """The team's channels that ``s.who`` is in."""
        channels = [c for c in s.all(Channel) if self._split(c.id)[0] == team]
        if not channels:
            raise ToolError("team_not_found", f"No team {team!r}. Use list_joined_teams to see your teams.")
        mine = [c for c in channels if s.who in c.members or s.who == "system"]
        if not mine:
            raise ToolError("not_a_member", f"You are not a member of team {team!r}.")
        return mine

    def _channel(self, s: State, channel: str) -> Channel:
        team, short = self._split(channel.lstrip("#"))
        if short and s.get(Channel, channel.lstrip("#")) is None:
            self._team(s, team)  # an unknown team gets its own error
            raise ToolError("channel_not_found",
                            f"No channel {short!r} in team {team!r}. Use list_channels to see the team's channels.")
        return super()._channel(s, channel)

    def _message(self, s: State, ch: Channel, message_id: str) -> Message:
        m = s.get(Message, message_id)
        if m is None or m.channel != ch.id:
            raise ToolError("message_not_found", f"No message {message_id!r} in {ch.id!r}.")
        return m

    # -- tools -----------------------------------------------------------------
    @tool
    def list_teams(self, s: State) -> list[dict[str, Any]]:
        """List the teams you are a member of, with the channels you are in."""
        teams: dict[str, list[str]] = {}
        for c in s.all(Channel):
            if s.who in c.members:
                team, short = self._split(c.id)
                teams.setdefault(team, []).append(short)
        return [{"team": t, "channels": chs} for t, chs in teams.items()]

    @tool
    def list_team_channels(self, s: State, team: str) -> list[dict[str, Any]]:
        """List the channels of one team that you are a member of."""
        msgs = s.all(Message)
        return [
            {"channel": self._split(c.id)[1], "id": c.id, "members": c.members, "topic": c.topic,
             "messages": sum(1 for m in msgs if m.channel == c.id)}
            for c in self._team(s, team)
        ]

    @tool
    def list_team_members(self, s: State, team: str) -> list[dict[str, Any]]:
        """List the people in any channel of a team, with their handle, name and role."""
        handles: list[str] = []
        for c in self._team(s, team):
            handles += [h for h in c.members if h not in handles]
        out = []
        for h in handles:
            p = s.people.get(h)
            out.append({"handle": h, "name": p.name if p else h, "role": p.role if p else ""})
        return out

    @tool
    def get_message(self, s: State, channel: str, message_id: str) -> dict[str, Any]:
        """Get one channel message and its replies."""
        ch = self._channel(s, channel)
        m = self._message(s, ch, message_id)
        out = self._out(s, m)
        out["replies"] = [self._out(s, r) for r in s.all(Message) if r.reply_to == m.id]
        return out

    @tool(mutating=True)
    def reply_to_message(self, s: State, channel: str, message_id: str, text: str) -> dict[str, Any]:
        """Reply to a channel message. A reply to a reply joins the same thread."""
        ch = self._channel(s, channel)
        m = self._message(s, ch, message_id)
        return self._post(s, ch, text, reply_to=m.reply_to or m.id)

    @tool
    def list_chats(self, s: State) -> list[dict[str, Any]]:
        """List the people you have direct messages with, most recent first."""
        last: dict[str, Message] = {}
        counts: dict[str, int] = {}
        for m in s.all(Message):
            if m.channel is None and s.who in (m.author, m.to):
                other = m.to if m.author == s.who else m.author
                last.pop(other, None)  # keep the most recent chat last
                last[other] = m
                counts[other] = counts.get(other, 0) + 1
        out = []
        for other, m in reversed(list(last.items())):
            p = s.people.get(other)
            out.append({"chat_id": other, "with": other, "name": p.name if p else other, "messages": counts[other],
                        "last_message": self._out(s, m)})
        return out

    # -- hooks -----------------------------------------------------------------
    def notify(self, action: Action, handle: str) -> str | None:
        if action.op == "reply_to_message" and not action.error and isinstance(action.result, dict):
            r = action.result
            ch = State(self, "system").get(Channel, r.get("channel", ""))
            if ch and handle in ch.members:
                return f"{r.get('author_name', r.get('author'))} replied in {self.name} #{r['channel']}: {r['text'][:120]}"
            return None
        return super().notify(action, handle)


def _in_channel(**rename: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Vendor ``team_id`` + ``channel_id`` -> the engine's ``team/channel``, renaming the other arguments."""

    def to_engine(args: dict[str, Any]) -> dict[str, Any]:
        top = args.get("top")
        if top is not None and (isinstance(top, bool) or not isinstance(top, int)):
            raise ToolError("invalid_arguments", "top: Input should be a valid integer")
        out = {"channel": f"{args.pop('team_id')}/{str(args.pop('channel_id')).lstrip('#')}"}
        unsupported = sorted(k for k in args if k not in rename)
        if unsupported:  # only when a captured schema has arguments this mapping doesn't know
            raise ToolError("invalid_arguments", "; ".join(f"{k}: not supported by the virtual server" for k in unsupported))
        out.update({rename[k]: v for k, v in args.items()})
        return out

    return to_engine


MAP = {
    "list_joined_teams": "list_teams",
    "list_channels": ("list_team_channels", {"team_id": "team"}),
    "list_channel_messages": ToolMap("read_channel", args=_in_channel(top="limit")),
    "get_channel_message": ToolMap("get_message", args=_in_channel(message_id="message_id")),
    "send_channel_message": ToolMap("post_message", args=_in_channel(content="text")),
    "reply_to_channel_message": ToolMap("reply_to_message", args=_in_channel(message_id="message_id", content="text")),
    "list_chats": "list_chats",
    "list_chat_messages": ("read_dms", {"chat_id": "with_person", "top": "limit"}),
    "send_chat_message": ("send_dm", {"chat_id": "to", "content": "text"}),
    "list_team_members": ("list_team_members", {"team_id": "team"}),
    "list_users": "list_people",
}


def teams_compatible(
    teams: dict[str, Iterable[str]] | None = None,
    *,
    name: str = "teams",
    schema: Any = SCHEMA,
    **chat_options: Any,
) -> Flavour:
    """Microsoft Teams-compatible chat tools over the ``Teams`` engine.

    ``teams`` maps each team to its channels, as for ``Teams``: ``{"Support": ["general", "refunds"]}``.
    ``chat_options`` go to ``Chat`` (members, history...). Channel keys there are ``team/channel``.
    """
    teams = {t: [c.lstrip("#") for c in chs] for t, chs in (teams or {"General": ["general"]}).items()}
    examples: list[tuple[str, dict[str, Any]]] = [("list_joined_teams", {})]
    team = next((t for t, chs in teams.items() if chs), None)
    if team is not None:
        where = {"team_id": team, "channel_id": teams[team][0]}
        examples += [
            ("list_channels", {"team_id": team}),
            ("send_channel_message", {**where, "content": "Hello team"}),
            ("list_channel_messages", where),
        ]
    examples.append(("list_users", {}))
    return flavour(
        TeamsEngine(teams, name=name, **chat_options),
        "teams",
        name=name,
        tools=from_mcp_schema(schema, strip_prefix="teams_"),
        map=MAP,
        examples=examples,
        summary="Microsoft Teams-compatible team chat (virtual): teams, channels, replies and one-on-one chats",
    )
