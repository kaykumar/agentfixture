"""A worked example: Slack-compatible chat tools on the generic ``Chat`` engine.

The tool schema in ``schemas/slack.tools.json`` is illustrative and hand-written in the style of a Slack MCP
server. It isn't the official schema of any server, and this flavour isn't affiliated with or endorsed by
Slack. To copy a real server, capture its tools and point ``schema`` at the file::

    agentfixture capture --command "<command that starts the server>" -o slack.tools.json
    agentfixture parity agentfixture.flavours.slack:slack_compatible --against slack.tools.json --exposed

The vendor's tool names start with ``slack_``, so the schema is loaded with ``strip_prefix="slack_"`` and the
component is called ``slack``: the run then exposes ``slack_post_message`` and friends, the vendor's own names.

Results look like Slack's Web API: ``{"ok": true, ...}`` with channel ids like ``C0K3J9QW2ZP``, user ids like
``U0...``, direct-message channels ``D0...`` and message timestamps like ``1767603600.000004``. Mentions in
message text read ``<@U0...>``. Errors are ``{"ok": false, "error": "channel_not_found"}``. Channel names
(``general``) and handles (``dana``) are still accepted as ids. ``vendor_shapes=False`` gives the engine's
results, ids and errors instead.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from ..components.chat import Chat, Message
from ..sdk.flavour import Flavour, ToolMap, flavour, from_mcp_schema
from ..sdk.vendor import IdKind, IdRequest, ShapeContext, VendorErrors, VendorShape, slack_style_id

SCHEMA = Path(__file__).parent / "schemas" / "slack.tools.json"

MAP: dict[str, Any] = {
    "list_channels": "list_channels",
    "post_message": ToolMap("post_message", args={"channel_id": "channel", "unfurl_links": None}),
    "get_channel_history": ("read_channel", {"channel_id": "channel"}),
    "send_direct_message": ("send_dm", {"user_id": "to"}),
    "get_users": "list_people",
}

SLACK_ID = r"\b{}0[A-Z0-9]{{9}}\b"


def _message_ts(req: IdRequest) -> str:
    """``<seconds>.<message number>``: the message's simulated send time, unique per message."""
    cx = req.context
    msg = cx.state.get(Message, req.engine_id)
    seconds = int(cx.time(msg.at if msg else (cx.run.now if cx.run else 0.0)).timestamp())
    n = (req.number() or 0) + req.attempt
    return f"{seconds}.{n % 1_000_000:06d}"


def _dm_key(a: str, b: str | None) -> str:
    return "|".join(sorted([a, b or ""]))


def _text(cx: ShapeContext, msg: Message | None, text: str) -> str:
    """Mentions of people become ``<@U0...>``, as Slack writes them."""
    for handle in (msg.mentions if msg else []):
        uid = cx.vendor_id("user", handle)
        text = re.sub(rf"<@{re.escape(handle)}>|@{re.escape(handle)}\b", f"<@{uid}>", text, flags=re.IGNORECASE)
    return text


def _message(cx: ShapeContext, m: dict[str, Any]) -> dict[str, Any]:
    msg = cx.state.get(Message, m["id"])
    out: dict[str, Any] = {"type": "message", "user": cx.vendor_id("user", m["author"]),
                           "text": _text(cx, msg, m["text"]), "ts": cx.vendor_id("ts", m["id"])}
    if m.get("reply_to"):
        out["thread_ts"] = cx.vendor_id("ts", m["reply_to"])
    return out


def _posted(r: dict[str, Any], cx: ShapeContext) -> dict[str, Any]:
    if r.get("channel"):
        channel = cx.vendor_id("channel", r["channel"])
    else:
        channel = cx.vendor_id("im", _dm_key(r["author"], r.get("to")))
    msg = _message(cx, r)
    return {"channel": channel, "ts": msg["ts"], "message": msg}


def _channels(r: list[dict[str, Any]], cx: ShapeContext) -> dict[str, Any]:
    return {
        "channels": [
            {"id": cx.vendor_id("channel", c["channel"]), "name": c["channel"], "is_channel": True,
             "is_private": False, "is_archived": False, "is_member": True, "num_members": len(c["members"]),
             "topic": {"value": c["topic"]}, "purpose": {"value": ""}}
            for c in r
        ],
        "response_metadata": {"next_cursor": ""},
    }


def _history(r: list[dict[str, Any]], cx: ShapeContext) -> dict[str, Any]:
    return {"messages": [_message(cx, m) for m in r], "has_more": False, "pin_count": 0,
            "response_metadata": {"next_cursor": ""}}


def _users(r: list[dict[str, Any]], cx: ShapeContext) -> dict[str, Any]:
    members = []
    for p in r:
        person = cx.people.get(p["handle"])
        profile = {"real_name": p["name"], "display_name": p["handle"], "title": p["role"]}
        if person is not None and getattr(person, "email", None):
            profile["email"] = person.email
        members.append({"id": cx.vendor_id("user", p["handle"]), "name": p["handle"], "real_name": p["name"],
                        "deleted": False, "is_bot": p["handle"] == "agent", "profile": profile})
    return {"members": members, "response_metadata": {"next_cursor": ""}}


def _error_body(code: str, message: str, err: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, "response_metadata": {"messages": [f"[ERROR] {message}"]}}


SHAPE = VendorShape(
    ids={
        "channel": IdKind(slack_style_id("C"), fields=("channel_id",), vendor_pattern=SLACK_ID.format("C")),
        "user": IdKind(slack_style_id("U"), fields=("user_id",), vendor_pattern=SLACK_ID.format("U")),
        "im": IdKind(slack_style_id("D"), vendor_pattern=SLACK_ID.format("D")),
        "ts": IdKind(_message_ts),
    },
    results={
        "list_channels": _channels,
        "post_message": _posted,
        "get_channel_history": _history,
        "send_direct_message": _posted,
        "get_users": _users,
    },
    envelope=lambda r, cx: {"ok": True, **r} if isinstance(r, dict) else r,
    errors=VendorErrors(_error_body, codes={
        "not_a_member": "not_in_channel",
        "unknown_person": "user_not_found",
        "empty_message": "no_text",
        "invalid_recipient": "invalid_arguments",
        "unknown_tool": "unknown_method",
    }),
    scan=("text",),
)


def slack_compatible(
    channels: Iterable[str] = ("general",),
    *,
    name: str = "slack",
    schema: Any = SCHEMA,
    vendor_shapes: bool = True,
    **chat_options: Any,
) -> Flavour:
    """Slack-compatible chat tools over the ``Chat`` engine. ``chat_options`` go to ``Chat`` (members, history...).

    ``vendor_shapes=False`` gives the engine's results, ids and errors instead of Slack-style ones.
    """
    return flavour(
        Chat(channels, name=name, **chat_options),
        "slack",
        name=name,
        tools=from_mcp_schema(schema, strip_prefix="slack_"),
        map=MAP,
        summary="Slack-compatible team chat (virtual): channels, @mentions and direct messages",
        shape=SHAPE if vendor_shapes else None,
    )
