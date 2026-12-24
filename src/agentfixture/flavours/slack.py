"""A worked example: Slack-compatible chat tools on the generic ``Chat`` engine.

The tool schema in ``schemas/slack.tools.json`` is illustrative and hand-written in the style of a Slack MCP
server. It isn't the official schema of any server, and this flavour isn't affiliated with or endorsed by
Slack. To copy a real server, capture its tools and point ``schema`` at the file::

    agentfixture capture --command "<command that starts the server>" -o slack.tools.json
    agentfixture parity agentfixture.flavours.slack:slack_compatible --against slack.tools.json --exposed

The vendor's tool names start with ``slack_``, so the schema is loaded with ``strip_prefix="slack_"`` and the
component is called ``slack``: the run then exposes ``slack_post_message`` and friends, the vendor's own names.
Channel and user ids are the engine's: channel names (``general``) and handles (``dana``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from ..components.chat import Chat
from ..sdk.flavour import Flavour, ToolMap, flavour, from_mcp_schema

SCHEMA = Path(__file__).parent / "schemas" / "slack.tools.json"

MAP = {
    "list_channels": "list_channels",
    "post_message": ToolMap("post_message", args={"channel_id": "channel", "unfurl_links": None}),
    "get_channel_history": ("read_channel", {"channel_id": "channel"}),
    "send_direct_message": ("send_dm", {"user_id": "to"}),
    "get_users": "list_people",
}


def slack_compatible(
    channels: Iterable[str] = ("general",),
    *,
    name: str = "slack",
    schema: Any = SCHEMA,
    **chat_options: Any,
) -> Flavour:
    """Slack-compatible chat tools over the ``Chat`` engine. ``chat_options`` go to ``Chat`` (members, history...)."""
    return flavour(
        Chat(channels, name=name, **chat_options),
        "slack",
        name=name,
        tools=from_mcp_schema(schema, strip_prefix="slack_"),
        map=MAP,
        summary="Slack-compatible team chat (virtual): channels, @mentions and direct messages",
    )
