"""The Microsoft Teams-compatible flavour over the Teams chat engine.

These tests check how vendor calls reach the engine, so they turn vendor shapes off and read the engine's
results, ids and error codes. tests/unit/test_vendor_shapes.py covers the Graph-style results (the default).
"""

import json

import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.cli import main
from agentfixture.components import Chat, Teams
from agentfixture.flavours import teams_compatible as _teams_compatible
from agentfixture.flavours.teams import MAP, SCHEMA, TeamsEngine
from agentfixture.humans import message, reply, send_dm
from agentfixture.parity import assert_parity, parity
from agentfixture.remote import Remote
from agentfixture.sdk import Flavour, ToolError
from agentfixture.spec import Action
from agentfixture.testkit import conformance

TARGET = "agentfixture.flavours.teams:teams_compatible"


def teams_compatible(*args, **kwargs):
    kwargs.setdefault("vendor_shapes", False)
    return _teams_compatible(*args, **kwargs)
TEAMS = {"Support": ["general", "#refunds"], "Eng": ["ops"]}


def env(*comps, humans=()):
    return Env.builder("t").with_(*comps).with_humans(*humans).build()


def raw_schema():
    return json.loads(SCHEMA.read_text())


@pytest.fixture(autouse=True)
def _no_profile_env(monkeypatch):
    monkeypatch.delenv("AGENTFIXTURE_PROFILE", raising=False)


def test_shape_names_and_labels():
    f = teams_compatible(TEAMS)
    assert isinstance(f, Flavour) and isinstance(f.engine, TeamsEngine)
    assert f.name == "teams" and f.kind == "chat" and f.vendor == "teams"
    assert f.summary.startswith("Microsoft Teams-compatible")
    raw = raw_schema()
    assert "not the official schema" in raw["_note"] and "not affiliated with or endorsed by Microsoft" in raw["_note"]
    assert f.channel_names == ["Support/general", "Support/refunds", "Eng/ops"]
    with env(f).run() as run:
        names = [t["name"] for t in run.tools(include_world_tools=False)]
        assert names == [t["name"] for t in raw["tools"]]  # the run exposes the vendor-style names
    assert teams_compatible(name="msteams").name == "msteams"
    assert teams_compatible().channel_names == ["General/general"]


def test_every_tool_maps_to_an_engine_tool():
    f = teams_compatible(TEAMS)
    assert {v: f.engine_tool(v) for v in f.tool_names()} == {
        "list_joined_teams": "list_teams",
        "list_channels": "list_team_channels",
        "list_channel_messages": "read_channel",
        "get_channel_message": "get_message",
        "send_channel_message": "post_message",
        "reply_to_channel_message": "reply_to_message",
        "list_chats": "list_chats",
        "list_chat_messages": "read_dms",
        "send_chat_message": "send_dm",
        "list_team_members": "list_team_members",
        "list_users": "list_people",
    }
    assert set(MAP) == set(f.tool_names())
    mutating = {t.name for t in f.tools() if t.mutating}
    assert mutating == {"send_channel_message", "reply_to_channel_message", "send_chat_message"}


def test_channels_messages_and_replies():
    with env(teams_compatible(TEAMS)).run() as run:
        assert run.call("teams_list_joined_teams") == [
            {"team": "Support", "channels": ["general", "refunds"]}, {"team": "Eng", "channels": ["ops"]}]
        chans = run.call("teams_list_channels", {"team_id": "Support"})
        assert [(c["channel"], c["id"]) for c in chans] == [("general", "Support/general"), ("refunds", "Support/refunds")]

        sent = run.call("teams_send_channel_message",
                        {"team_id": "Support", "channel_id": "#refunds", "content": "refund for @agent?"})
        assert sent["channel"] == "Support/refunds" and "reply_to" not in sent
        r1 = run.call("teams_reply_to_channel_message",
                      {"team_id": "Support", "channel_id": "refunds", "message_id": sent["id"], "content": "yes"})
        assert r1["reply_to"] == sent["id"]
        # a reply to a reply joins the same thread
        r2 = run.call("teams_reply_to_channel_message",
                      {"team_id": "Support", "channel_id": "refunds", "message_id": r1["id"], "content": "done"})
        assert r2["reply_to"] == sent["id"]

        got = run.call("teams_get_channel_message",
                       {"team_id": "Support", "channel_id": "refunds", "message_id": sent["id"]})
        assert got["text"] == "refund for @agent?" and [r["text"] for r in got["replies"]] == ["yes", "done"]
        listed = run.call("teams_list_channel_messages", {"team_id": "Support", "channel_id": "refunds", "top": 2})
        assert [m["text"] for m in listed] == ["yes", "done"]
        assert run.call("teams_list_channels", {"team_id": "Support"})[1]["messages"] == 3

        msgs = run["teams"].messages
        assert msgs.where(reply_to=sent["id"]).count() == 2 and msgs.first().mentions == ["agent"]
        # the log records vendor names and the arguments the agent sent
        logged = run.actions.where(component="teams", op="send_channel_message").first()
        assert logged.args == {"team_id": "Support", "channel_id": "#refunds", "content": "refund for @agent?"}
        events = [e for e in run.events if e.type == "chat.message"]
        assert "reply_to" not in events[0].data and events[1].data["reply_to"] == sent["id"]


def test_chats_members_and_users():
    dana = Human("Dana", handle="dana", role="support lead")
    lee = Human("Lee", handle="lee")
    f = teams_compatible(TEAMS, members={"Eng/ops": ["agent", "lee"]})
    with env(f, humans=[dana, lee]).run() as run:
        assert run.call("teams_list_chats") == []
        run.call("teams_send_chat_message", {"chat_id": "dana", "content": "hi Dana"})
        run.call("teams_send_chat_message", {"chat_id": "@lee", "content": "hi Lee"})
        run.call_as("human:dana", "teams", "send_dm", {"to": "agent", "text": "hello back"})
        chats = run.call("teams_list_chats")
        assert [(c["chat_id"], c["messages"]) for c in chats] == [("dana", 2), ("lee", 1)]
        assert chats[0]["name"] == "Dana" and chats[0]["last_message"]["text"] == "hello back"
        thread = run.call("teams_list_chat_messages", {"chat_id": "dana", "top": 1})
        assert [m["text"] for m in thread] == ["hello back"]

        assert [m["handle"] for m in run.call("teams_list_team_members", {"team_id": "Eng"})] == ["agent", "lee"]
        support = run.call("teams_list_team_members", {"team_id": "Support"})
        assert {"handle": "dana", "name": "Dana", "role": "support lead"} in support
        assert [u["handle"] for u in run.call("teams_list_users")] == ["agent", "dana", "lee"]


def test_members_without_a_person_record():
    f = teams_compatible({"Ops": ["x"]}, members={"Ops/x": ["agent", "ghost"]})
    with env(f).run() as run:
        assert run.call("teams_list_team_members", {"team_id": "Ops"})[1] == {"handle": "ghost", "name": "ghost",
                                                                               "role": ""}
        assert run.call_as("system", "teams", "list_team_channels", {"team": "Ops"})[0]["id"] == "Ops/x"


@pytest.mark.parametrize("tool, args, code", [
    ("teams_list_channels", {"team_id": "Nope"}, "team_not_found"),
    ("teams_list_team_members", {"team_id": "Nope"}, "team_not_found"),
    ("teams_list_channels", {"team_id": "Eng"}, "not_a_member"),
    ("teams_list_channel_messages", {"team_id": "Nope", "channel_id": "general"}, "team_not_found"),
    ("teams_send_channel_message", {"team_id": "Support", "channel_id": "nope", "content": "x"}, "channel_not_found"),
    ("teams_send_channel_message", {"team_id": "Eng", "channel_id": "ops", "content": "x"}, "not_a_member"),
    ("teams_send_channel_message", {"team_id": "Support", "channel_id": "general", "content": "  "}, "empty_message"),
    ("teams_get_channel_message", {"team_id": "Support", "channel_id": "general", "message_id": "msg_404"},
     "message_not_found"),
    ("teams_reply_to_channel_message",
     {"team_id": "Support", "channel_id": "general", "message_id": "msg_404", "content": "x"}, "message_not_found"),
    ("teams_send_chat_message", {"chat_id": "nobody", "content": "x"}, "unknown_person"),
    ("teams_list_channel_messages", {"team_id": "Support", "channel_id": "general", "top": "five"},
     "invalid_arguments"),
    ("teams_list_channel_messages", {"team_id": "Support"}, "invalid_arguments"),
    ("teams_send_chat_message", {"chat_id": "agent", "text": "x"}, "invalid_arguments"),
])
def test_errors(tool, args, code):
    f = teams_compatible(TEAMS, members={"Eng/ops": ["someone"]})
    with env(f).run() as run:
        with pytest.raises(ToolError) as e:
            run.call(tool, args)
        assert e.value.code == code
        assert run.log[-1].error is not None


def test_error_messages_use_vendor_names():
    with env(teams_compatible(TEAMS)).run() as run:
        with pytest.raises(ToolError, match="channel_id: Field required"):
            run.call("teams_list_channel_messages", {"team_id": "Support"})
        with pytest.raises(ToolError, match="text: Extra inputs are not permitted; content: Field required"):
            run.call("teams_send_chat_message", {"chat_id": "agent", "text": "x"})
        with pytest.raises(ToolError, match="top: Input should be a valid integer"):
            run.call("teams_list_channel_messages", {"team_id": "Support", "channel_id": "general", "top": True})
        # a reply must be in the same channel as the message it answers
        first = run.call("teams_send_channel_message", {"team_id": "Support", "channel_id": "general", "content": "a"})
        with pytest.raises(ToolError, match="No message 'msg_1' in 'Support/refunds'"):
            run.call("teams_reply_to_channel_message",
                     {"team_id": "Support", "channel_id": "refunds", "message_id": first["id"], "content": "b"})


def test_a_captured_schema_with_extra_arguments():
    raw = raw_schema()
    send = next(t for t in raw["tools"] if t["name"] == "teams_send_channel_message")
    send["inputSchema"]["properties"]["content_type"] = {"type": "string", "enum": ["text", "html"]}
    with env(teams_compatible(TEAMS, schema=raw)).run() as run:
        with pytest.raises(ToolError, match="content_type: not supported by the virtual server"):
            run.call("teams_send_channel_message",
                     {"team_id": "Support", "channel_id": "general", "content": "x", "content_type": "html"})
        assert run.call("teams_send_channel_message",
                        {"team_id": "Support", "channel_id": "general", "content": "x"})["text"] == "x"


def test_humans_see_and_react_to_messages_posted_through_the_flavour():
    priya = Human("Priya", handle="priya",
                  behaviour=Scripted(latency=60).on(message("Support/general"), reply("on it, {author}")))
    sam = Human("Sam", handle="sam",
                behaviour=Scripted().on(message("Support/general", contains="dm me"), send_dm("agent", "hi")))
    f = teams_compatible(TEAMS, members={"Eng/ops": ["agent"]})
    with env(f, humans=[priya, sam]).run() as run:
        sent = run.call("teams_send_channel_message",
                        {"team_id": "Support", "channel_id": "general", "content": "help please, dm me @priya"})
        waited = run.call("world_wait", {"minutes": 5})
        notes = " | ".join(waited["notifications"])
        assert "Priya posted in teams #Support/general: on it, agent" in notes
        assert "Sam sent you a direct message in teams: hi" in notes
        texts = run["teams"].messages.where(channel="Support/general").values("text")
        assert texts[:2] == ["help please, dm me @priya", "on it, agent"]
        assert any("help please" in line for line in run.visible_history("priya"))
        assert not any("help please" in line for line in run.visible_history("nobody"))

        # replies made through the flavour trigger people too, and notify the channel's members
        run.call("teams_reply_to_channel_message",
                 {"team_id": "Support", "channel_id": "general", "message_id": sent["id"], "content": "thanks"})
        waited = run.call("world_wait", {"minutes": 5})
        assert "Priya posted in teams #Support/general: on it, agent" in " | ".join(waited["notifications"])
        comp = run.components["teams"]
        rep = run.actions.where(op="reply_to_channel_message").first()
        assert comp.notify(rep, "priya") == "Agent replied in teams #Support/general: thanks"
        assert comp.notify(rep, "nobody") is None
        post = run.actions.where(op="send_channel_message").first()
        assert comp.notify(post, "priya").startswith("Agent posted in teams #Support/general")
        failed = Action(1, 0.0, "teams", "reply_to_channel_message", {}, None, "boom", True, "agent")
        assert comp.notify(failed, "priya") is None
        assert run.call("teams_list_chats")[0]["chat_id"] == "sam"
        assert "#Support/general" in comp.describe()[0]


def test_report_shows_vendor_tools_and_errors():
    with env(teams_compatible(TEAMS)).run() as run:
        run.call("teams_send_channel_message", {"team_id": "Support", "channel_id": "general", "content": "hello"})
        with pytest.raises(ToolError):
            run.call("teams_list_channels", {"team_id": "Nope"})
        text = str(run.report())
    assert "Components: teams (sim)" in text
    assert "teams.send_channel_message" in text and "teams.list_channels" in text
    assert "team_not_found: No team 'Nope'" in text


def test_snapshots_and_conformance():
    f = teams_compatible(TEAMS)
    assert conformance(f).ok
    assert conformance(teams_compatible({"Empty": []})).ok  # a team with no channels: fewer examples
    assert [e[0] for e in teams_compatible({"Empty": []}).examples] == ["list_joined_teams", "list_users"]
    with env(f).run() as run:
        snap = run.components["teams"].snapshot()
        run.call("teams_send_channel_message", {"team_id": "Support", "channel_id": "general", "content": "x"})
        run.components["teams"].restore(snap)
        assert run["teams"].messages.count() == 0


def test_parity_against_its_own_schema():
    report = assert_parity(teams_compatible(), SCHEMA, exposed=True)
    assert report.ok and len(report.matched) == 11 and "OK (11 of 11 reference tools match)" in str(report)
    without_prefix = parity(teams_compatible(), SCHEMA)
    assert not without_prefix.ok and "exposed=True" in without_prefix.hints[0]
    drifted = raw_schema()
    drifted["tools"][0]["description"] += " Archived teams are left out."
    report = parity(teams_compatible(), drifted, exposed=True)
    assert list(report.changed) == ["teams_list_joined_teams"]


def test_parity_cli(capsys):
    assert main(["parity", TARGET, "--against", str(SCHEMA), "--exposed"]) == 0
    assert "OK (11 of 11" in capsys.readouterr().out


def test_the_built_in_teams_component_is_unchanged():
    from agentfixture import registry

    assert registry.get("teams") is Teams
    assert [t.name for t in Teams().tools()] == [t.name for t in Chat().tools()]


def test_build_from_a_config_file(tmp_path):
    cfg = {
        "name": "support",
        "components": {
            "teams": {
                "component": TARGET,
                "options": {"teams": {"Support": ["general", "refunds"]}, "members": {"Support/refunds": ["agent"]},
                            "vendor_shapes": False},
                "real": {"command": ["teams-mcp"], "env": {"TEAMS_TOKEN": "${TEAMS_TOKEN}"}},
            },
            "chat": "teams",  # the registry name still means the built-in component
        },
        "profiles": {"test": {"default": "sim"}, "prod": {"default": "real", "chat": "sim"}},
    }
    p = tmp_path / "support.json"
    p.write_text(json.dumps(cfg))
    sim = Env.from_config(p)
    teams, chat = sim.components
    assert isinstance(teams, Flavour) and teams.name == "teams" and type(chat) is Teams
    with sim.run() as run:
        run.call("teams_send_channel_message", {"team_id": "Support", "channel_id": "refunds", "content": "hi"})
        assert run.call("teams_list_joined_teams")[0]["channels"] == ["general", "refunds"]
        assert run.call("chat_list_channels")[0]["channel"] == "General/general"

    real = Env.from_config(p, profile="prod")
    remote = real.components[0]
    assert isinstance(remote, Remote) and remote.name == "teams" and remote.mode == "real"
    # metadata for the real server's tools defaults to the flavour's, by the same names
    assert set(remote.defaults) == set(teams.tool_names())
    assert remote.defaults["send_channel_message"].mutating


def test_engine_hooks_directly():
    eng = TeamsEngine({"Support": ["general"]})
    assert [t.name for t in eng.tools()][-6:] == ["list_teams", "list_team_channels", "list_team_members",
                                                  "get_message", "reply_to_message", "list_chats"]
    unknown = Action(1, 0.0, "teams", "list_people", {}, [], None, False, "agent")
    assert eng.notify(unknown, "agent") is None
