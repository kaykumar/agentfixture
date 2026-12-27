"""Vendor flavours: vendor tool names, descriptions and schemas on top of an engine component."""

import copy
import json

import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.components import Chat, Payments
from agentfixture.flavours import slack_compatible
from agentfixture.flavours.slack import SCHEMA
from agentfixture.humans import message, reply, send_dm
from agentfixture.sdk import Component, Flavour, ToolError, ToolMap, ToolSpec, flavour, from_mcp_schema, tool
from agentfixture.spec import Action
from agentfixture.testkit import conformance

VENDOR_TOOLS = {
    "tools": [
        {"name": "chat-postMessage", "description": "Sends a message to a channel.",
         "inputSchema": {"type": "object",
                         "properties": {"channel": {"type": "string"}, "text": {"type": "string"},
                                        "mrkdwn": {"type": "boolean"}},
                         "required": ["channel", "text"]}},
        {"name": "conversationsHistory", "description": "Fetches a conversation's history of messages.",
         "inputSchema": {"type": "object",
                         "properties": {"channel": {"type": "string"}, "limit": {"type": "integer"}},
                         "required": ["channel"]}},
        {"name": "list_channels", "description": "Lists all channels in a workspace.",
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "files_upload", "description": "Uploads a file.", "inputSchema": {"type": "object"}},
    ]
}


def vendor_chat(**kw):
    return flavour(
        Chat(["general", "ops"]), "acme-chat",
        tools=from_mcp_schema(VENDOR_TOOLS),
        map={
            "chat-postMessage": ToolMap("post_message", args={"mrkdwn": None}),
            "conversationsHistory": "read_channel",
        },
        hide=["files_upload"],
        **kw,
    )


def env(*comps, humans=()):
    return Env.builder("t").with_(*comps).with_humans(*humans).build()


# -- loading schemas ----------------------------------------------------------------------------------


def test_from_mcp_schema_accepts_all_shapes(tmp_path):
    path = tmp_path / "tools.json"
    path.write_text(json.dumps(VENDOR_TOOLS))
    by_path = from_mcp_schema(path)
    by_str = from_mcp_schema(str(path))
    assert [t.name for t in by_path] == [t.name for t in by_str] == [t["name"] for t in VENDOR_TOOLS["tools"]]
    assert by_path[0].input_schema["required"] == ["channel", "text"]
    rpc = from_mcp_schema({"jsonrpc": "2.0", "id": 1, "result": VENDOR_TOOLS})
    bare = from_mcp_schema(VENDOR_TOOLS["tools"])
    assert [t.name for t in rpc] == [t.name for t in bare] == [t.name for t in by_path]
    snake = from_mcp_schema([{"name": "a", "input_schema": {"type": "object", "properties": {"x": {}}}}])
    assert snake[0].input_schema["properties"] == {"x": {}} and snake[0].description == ""
    assert from_mcp_schema([{"name": "b"}])[0].input_schema == {"type": "object", "properties": {}}
    spec = ToolSpec("c", "d", {"type": "object"})
    copied = from_mcp_schema([spec])[0]
    assert copied == spec and copied is not spec
    assert [t.name for t in from_mcp_schema(VENDOR_TOOLS, strip_prefix="conv")][1] == "ersationsHistory"


def test_from_mcp_schema_accepts_mcp_tool_objects():
    types = pytest.importorskip("mcp.types")
    t = types.Tool(name="x", description="Does x.", inputSchema={"type": "object", "properties": {}})
    assert from_mcp_schema([t])[0].name == "x"


@pytest.mark.parametrize("bad, match", [
    ({"nope": []}, "needs a 'tools' list"),
    ("not json".split(), "at least a 'name'"),
    (42, "Expected a list"),
    ([{"description": "no name"}], "at least a 'name'"),
])
def test_from_mcp_schema_rejects_bad_input(bad, match):
    with pytest.raises(ValueError, match=match):
        from_mcp_schema(bad)


# -- the vendor surface -------------------------------------------------------------------------------


def test_vendor_names_descriptions_and_schemas_are_verbatim():
    f = vendor_chat()
    assert isinstance(f, Flavour) and isinstance(f, Component)
    assert f.name == "acme_chat" and f.vendor == "acme-chat" and f.kind == "chat"
    assert f.tool_names() == ["chat-postMessage", "conversationsHistory", "list_channels"]
    specs = {t.name: t for t in f.tools()}
    for raw in VENDOR_TOOLS["tools"][:3]:
        assert specs[raw["name"]].description == raw["description"]
        assert specs[raw["name"]].input_schema == raw["inputSchema"]
    assert specs["chat-postMessage"].mutating and not specs["conversationsHistory"].mutating
    assert f.engine_tool("conversationsHistory") == "read_channel"
    # tools() hands out copies
    f.tools()[0].input_schema["properties"].clear()
    assert f.tools()[0].input_schema["properties"]
    assert "acme-chat" in repr(f) and "Chat" in repr(f)
    assert f.summary.startswith("acme-chat-compatible")


def test_map_only_flavour_derives_schemas_and_passes_unmapped_tools_through():
    f = flavour(
        Chat(), "chatco",
        map={"send_message": ("post_message", {"channel_id": "channel"}),
             "history": ToolMap("read_channel", args={"channel_id": "channel"}, defaults={"limit": 5},
                                 description="Read a channel's recent history."),
             "dropped": "read_dms"},
        descriptions={"list_people": "Everyone in the workspace, with handles."},
        hide=["read_dms", "dropped"],
    )
    names = f.tool_names()
    assert "dropped" not in names
    assert names[:2] == ["send_message", "history"]
    assert "post_message" not in names and "read_channel" not in names and "read_dms" not in names
    assert {"list_channels", "send_dm", "list_people"} <= set(names)
    specs = {t.name: t for t in f.tools()}
    send = specs["send_message"].input_schema
    assert set(send["properties"]) == {"channel_id", "text"} and send["required"] == ["channel_id", "text"]
    assert specs["send_message"].description == Chat().tools()[2].description
    hist = specs["history"]
    assert hist.description == "Read a channel's recent history." and hist.input_schema["required"] == ["channel_id"]
    assert specs["list_people"].description == "Everyone in the workspace, with handles."
    # defaults that cover every required engine argument drop "required" entirely
    g = flavour(Chat(), "c2", map={"general_history": ToolMap("read_channel", defaults={"channel": "general"})})
    assert "required" not in {t.name: t for t in g.tools()}["general_history"].input_schema
    # flavour examples are the engine's, translated to vendor names
    assert ("send_message", {"channel_id": "general", "text": "Hello team"}) in f.examples
    assert ("history", {"channel_id": "general"}) in f.examples


def test_calls_route_to_the_engine_and_the_log_records_vendor_names():
    f = vendor_chat()
    with env(f).run() as run:
        exposed = [t["name"] for t in run.tools(include_world_tools=False)]
        assert exposed == ["acme_chat_chat-postMessage", "acme_chat_conversationsHistory", "acme_chat_list_channels"]
        out = run.call("acme_chat_chat-postMessage", {"channel": "ops", "text": "deploying", "mrkdwn": True})
        assert out["channel"] == "ops" and out["text"] == "deploying"
        hist = run.call("acme_chat_conversationsHistory", {"channel": "ops", "limit": 5})
        assert [m["text"] for m in hist] == ["deploying"]
        # typed state queries work through the flavour
        assert run["acme_chat"].messages.where(channel="ops").count() == 1
        assert run.actions.where(component="acme_chat", op="chat-postMessage").count() == 1
        a = run.log[-2]
        assert a.op == "chat-postMessage" and a.mutating and a.args == {"channel": "ops", "text": "deploying", "mrkdwn": True}
        assert run.log[-1].op == "conversationsHistory" and not run.log[-1].mutating
        assert run.components["acme_chat"].channel_names == ["general", "ops"]  # engine attributes pass through
        assert run.components["acme_chat"].view().kind == "chat"
        assert run.components["acme_chat"].view().options == {"vendor": "acme-chat"}
        assert any("deploying" in line for line in run.components["acme_chat"].describe())


def test_argument_errors_use_vendor_names_and_are_logged():
    f = flavour(Chat(), "chatco", map={"send_message": ("post_message", {"channel_id": "channel"}),
                                       "history": ("read_channel", {"channel_id": "channel"})})
    with env(f).run() as run:
        with pytest.raises(ToolError, match="channel_id: Field required"):
            run.call("chatco_send_message", {"text": "hi"})
        with pytest.raises(ToolError, match="channel: Extra inputs are not permitted"):
            run.call("chatco_send_message", {"channel": "general", "channel_id": "general", "text": "hi"})
        with pytest.raises(ToolError, match="^invalid_arguments: limit: Input should be a valid integer"):
            run.call("chatco_history", {"channel_id": "general", "limit": "lots"})
        # engine type errors are reported with the vendor's argument name
        with pytest.raises(ToolError, match="channel_id: Input should be a valid string"):
            run.call("chatco_history", {"channel_id": 7})
        # errors from the engine's own logic come through unchanged
        with pytest.raises(ToolError, match="channel_not_found"):
            run.call("chatco_send_message", {"channel_id": "nowhere", "text": "hi"})
        errors = [a for a in run.log if a.component == "chatco"]
        assert [a.op for a in errors] == ["send_message", "send_message", "history", "history", "send_message"]
        assert all(a.error for a in errors)
        assert errors[0].args == {"text": "hi"}


def test_direct_calls_unknown_tools_and_not_running():
    f = vendor_chat()
    with pytest.raises(RuntimeError, match="isn't running"):
        f.call("list_channels")
    with env(f).run() as run:
        comp = run.components["acme_chat"]
        with pytest.raises(ToolError, match="unknown_tool"):
            comp.call("post_message", {"channel": "ops", "text": "x"})  # the agent only sees vendor tools
        with pytest.raises(ToolError, match="unknown_tool"):
            comp.call("files_upload", {})
        assert run.log[-1].op == "files_upload" and run.log[-1].error.startswith("unknown_tool")
        # anyone but the agent may also use the engine's own tool names (humans do)
        out = comp.call("post_message", {"channel": "ops", "text": "from the system"}, actor="system")
        assert out["author"] == "system" and run.log[-1].op == "post_message"
        # log_as passes through for engine-name calls too
        comp.call("list_channels", {}, actor="system", log_as=("listing", {"why": "test"}))
        assert run.log[-1].op == "listing" and run.log[-1].args == {"why": "test"}


def test_mapping_functions():
    def to_engine(args):
        if args.get("boom"):
            raise KeyError("boom")
        if args.get("bad"):
            raise ToolError("bad_request", "Bad request.")
        return {"channel": args["where"].lstrip("#"), "text": args.get("msg", "")}

    schema = {"type": "object",
              "properties": {"where": {"type": "string"}, "msg": {"type": "string"},
                             "boom": {"type": "boolean"}, "bad": {"type": "boolean"}},
              "required": ["where"]}
    f = flavour(Chat(["ops"]), "fnchat", map={"say": ToolMap("post_message", args=to_engine, schema=schema)})
    assert f.tools()[0].input_schema == schema
    assert ("say", {"channel": "ops", "text": "Hello team"}) not in f.examples  # can't invert a function
    with env(f).run() as run:
        assert run.call("fnchat_say", {"where": "#ops", "msg": "hi"})["channel"] == "ops"
        with pytest.raises(ToolError, match="bad_request"):
            run.call("fnchat_say", {"where": "ops", "bad": True})
        with pytest.raises(KeyError):
            run.call("fnchat_say", {"where": "ops", "boom": True})
        assert run.log[-1].error.startswith("internal_error")
        # notify falls back to the raw args when the mapping function fails
        comp = run.components["fnchat"]
        bad = Action(99, 0.0, "fnchat", "say", {"where": "ops", "boom": True}, {"channel": "ops"}, None, True, "agent")
        assert comp._engine_action(bad).args == bad.args and comp._engine_action(bad).op == "post_message"


def test_snapshot_restore_and_isolation():
    f = vendor_chat()
    with env(f).run() as run:
        comp = run.components["acme_chat"]
        snap = comp.snapshot()
        run.call("acme_chat_chat-postMessage", {"channel": "ops", "text": "one"})
        assert len(comp.dump()["messages"]) == 1
        comp.restore(snap)
        assert comp.dump().get("messages", []) == []
        run.call("acme_chat_chat-postMessage", {"channel": "ops", "text": "two"})
        run.reset()
        assert run["acme_chat"].messages.count() == 0
    # the blueprint was never touched, and its engine is a copy of the one passed in
    engine = Chat(["general"])
    g = flavour(engine, "x", map={"say": "post_message"})
    assert g.engine is not engine and engine.name == "chat" and g.engine.name == "x"
    g2 = copy.deepcopy(g)
    assert g2.engine is not g.engine and g2.tool_names() == g.tool_names()
    with env(g).run() as run:
        pass
    g.teardown()
    assert g._store is None


def test_humans_see_and_react_to_a_flavour():
    ops = Human("Olu", handle="olu", behaviour=Scripted(latency=60).on(message("ops"), reply("on it, {author}")))
    fin = Human("Fin", handle="fin", behaviour=Scripted().on(message("ops", contains="dm me"), send_dm("agent", "hi")))
    f = vendor_chat()
    with env(f, humans=[ops, fin]).run() as run:
        run.call("acme_chat_chat-postMessage", {"channel": "ops", "text": "help please, dm me @olu"})
        waited = run.call("world_wait", {"minutes": 5})
        notes = " | ".join(waited["notifications"])
        assert "Olu posted in acme_chat #ops: on it, agent" in notes
        assert "Fin sent you a direct message in acme_chat: hi" in notes
        texts = run["acme_chat"].messages.where(channel="ops").values("text")
        assert texts == ["help please, dm me @olu", "on it, agent"]
        # visible_to briefs LLM-driven humans from the engine's history
        assert any("help please" in line for line in run.visible_history("olu"))
        comp = run.components["acme_chat"]
        agent_post = run.actions.where(op="chat-postMessage").first()
        assert comp.notify(agent_post, "olu").startswith("Agent posted in acme_chat #ops")
        assert comp.notify(agent_post, "nobody") is None
        unknown = Action(1, 0.0, "acme_chat", "mystery", {}, {"text": "x"}, None, False, "agent")
        assert comp.notify(unknown, "olu") is None


def test_conformance_passes_for_flavours():
    assert conformance(vendor_chat()).ok
    assert conformance(slack_compatible(["general", "ops"])).ok
    pay = flavour(Payments(), "payco", map={"issue_refund": "create_refund"})
    assert conformance(pay).ok


def test_slack_example():
    f = slack_compatible(["general", "ops"], members={"ops": ["agent"]})
    assert f.name == "slack" and f.kind == "chat"
    assert f.summary.startswith("Slack-compatible")
    raw = json.loads(SCHEMA.read_text())
    assert "not the official schema" in raw["_note"]
    with env(f).run() as run:
        names = [t["name"] for t in run.tools(include_world_tools=False)]
        assert names == [t["name"] for t in raw["tools"]]  # the run exposes the vendor's own names
        posted = run.call("slack_post_message", {"channel_id": "ops", "text": "hello", "unfurl_links": False})
        assert posted["ok"] and posted["message"]["text"] == "hello"
        history = run.call("slack_get_channel_history", {"channel_id": posted["channel"]})
        assert history["messages"][0]["ts"] == posted["ts"]
        users = run.call("slack_get_users")["members"]
        assert [(u["name"], u["real_name"]) for u in users] == [("agent", "Agent")]
        with pytest.raises(ToolError, match="user_not_found"):
            run.call("slack_send_direct_message", {"user_id": "nobody", "text": "x"})
        assert [c["name"] for c in run.call("slack_list_channels")["channels"]] == ["general", "ops"]
    plain = slack_compatible(["general"], vendor_shapes=False)  # the engine's results
    with env(plain).run() as run:
        assert run.call("slack_get_users") == [{"handle": "agent", "name": "Agent", "role": "AI agent under test"}]
        with pytest.raises(ToolError, match="unknown_person"):
            run.call("slack_send_direct_message", {"user_id": "nobody", "text": "x"})


# -- mistakes flavour authors make get clear errors ---------------------------------------------------


@pytest.mark.parametrize("kwargs, match", [
    (dict(map={"x": "nope"}), "maps to 'nope', which the Chat engine doesn't have"),
    (dict(map={"x": 42}), "must be an engine tool name"),
    (dict(map={"x": ("post_message", {"chan": "nope"})}), "maps 'chan' to 'nope'"),
    (dict(map={"x": ("post_message", {"a": "channel", "b": "channel"})}), "both map to engine argument 'channel'"),
    (dict(map={"x": ToolMap("post_message", defaults={"zzz": 1})}), "defaults for arguments"),
    (dict(map={"bad.name": "post_message"}), "isn't valid for model APIs"),
    (dict(map={"x" * 60: "post_message"}), "longer than 64"),
    (dict(map={"x": ("post_message", {"text": "channel"})}), "would both be called 'text'"),
    (dict(map={"x": ToolMap("post_message", args=lambda a: a)}), "needs ToolMap\\(schema=...\\)"),
    (dict(hide=["nope"]), "hide names tools that don't exist"),
    (dict(descriptions={"nope": "x"}), "descriptions names tools"),
    (dict(hide=["list_channels", "read_channel", "post_message", "send_dm", "read_dms", "list_people"]),
     "would offer no tools"),
])
def test_mapping_mistakes(kwargs, match):
    with pytest.raises((ValueError, TypeError), match=match):
        flavour(Chat(), "vendor", **kwargs)


@pytest.mark.parametrize("tools, kwargs, match", [
    ([{"name": "a"}, {"name": "a"}], {}, "more than once: a"),
    ([{"name": "list_channels"}], {"map": {"zz": "post_message"}}, "aren't in the vendor schema: zz"),
    ([{"name": "upload"}], {}, "Vendor tool 'upload' has no engine tool"),
    ([{"name": "say", "inputSchema": {"type": "object", "properties": {"channel": {}, "text": {}, "thread": {}}}}],
     {"map": {"say": "post_message"}}, "takes 'thread', which engine tool 'post_message' has no argument for"),
    ([{"name": "say", "inputSchema": {"type": "object", "properties": {"text": {}}}}],
     {"map": {"say": "post_message"}}, "needs \\['channel'\\], but vendor tool 'say' never sends them"),
])
def test_vendor_schema_mistakes(tools, kwargs, match):
    with pytest.raises(ValueError, match=match):
        flavour(Chat(), "vendor", tools=tools, **kwargs)


def test_vendor_schema_with_defaults_and_overrides():
    tools = [{"name": "say", "description": "Say something in the main channel.",
              "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]
    f = flavour(Chat(), "v", tools=tools,
                map={"say": ToolMap("post_message", defaults={"channel": "general"}, mutating=True, risk="medium")},
                descriptions={"say": "Overridden description."})
    spec = f.tools()[0]
    assert spec.description == "Overridden description." and spec.risk == "medium" and spec.mutating
    with env(f).run() as run:
        assert run.call("v_say", {"text": "hi"})["channel"] == "general"


def test_engine_must_be_a_component_instance():
    with pytest.raises(TypeError, match="engine component instance"):
        flavour(Chat, "x")

    class Tiny(Component):
        name = "tiny"

        @tool
        def ping(self, s) -> str:
            """Reply with pong, to check the component is alive."""
            return "pong"

    f = flavour(Tiny(), "Tiny Co", map={"healthcheck": "ping"})
    assert f.name == "tiny_co" and f.examples == []
    with env(f).run() as run:
        assert run.call("tiny_co_healthcheck") == "pong"
    # engine attributes that don't exist raise the usual error, and private names never forward
    with pytest.raises(AttributeError):
        _ = f.nonexistent
    with pytest.raises(AttributeError):
        _ = f._private_thing
    blank = Flavour.__new__(Flavour)
    with pytest.raises(AttributeError):
        _ = blank.anything


def test_vendor_only_tools_on_the_flavour():
    from agentfixture.components.chat import Message

    f = vendor_chat()

    @f.tool(mutating=True, description="Delete every message in a channel.")
    def clear_channel(s, channel: str) -> dict:
        gone = s.all(Message, channel=channel)
        for m in gone:
            s.delete(m)
        s.emit("chat.cleared", channel=channel)
        return {"deleted": len(gone)}

    assert f.tool_names()[-1] == "clear_channel" and f.tools()[-1].mutating
    with pytest.raises(ValueError, match="already has a tool 'list_channels'"):
        f.tool(lambda s: None, name="list_channels")

    class Sub(Flavour):
        @tool
        def list_channels(self, s) -> list:
            """A clashing tool defined on a Flavour subclass."""
            return []

    with pytest.raises(ValueError, match="already has a tool 'list_channels'"):
        Sub(Chat(), "sub")

    with env(f).run() as run:
        run.call("acme_chat_chat-postMessage", {"channel": "ops", "text": "x"})
        assert run.call("acme_chat_clear_channel", {"channel": "ops"}) == {"deleted": 1}
        assert run["acme_chat"].messages.count() == 0
        assert run.log[-1].op == "clear_channel" and run.log[-1].mutating
        assert run.events[-1].type == "chat.cleared" and run.events[-1].component == "acme_chat"
