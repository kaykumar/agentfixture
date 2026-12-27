"""Vendor shapes for flavours: id makers, the Salesforce checksum, the run's id map, results and errors."""

import json
import re
import uuid

import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.components import Chat
from agentfixture.humans import on_event
from agentfixture.sdk import (
    Flavour,
    IdKind,
    ResultMap,
    State,
    ToolError,
    ToolMap,
    VendorErrors,
    VendorShape,
    flavour,
    guid,
    prefixed,
    salesforce_id,
    slack_style_id,
)
from agentfixture.sdk.vendor import (
    IdRequest,
    ShapeContext,
    VendorIds,
    camel,
    is_salesforce_id,
    salesforce_checksum,
    salesforce_id18,
    salesforce_normalize,
)


def env(*comps, humans=()):
    return Env.builder("t").with_(*comps).with_humans(*humans).build()


# -- Salesforce ids ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("id15, id18", [
    ("001A0000006Vm9r", "001A0000006Vm9rIAC"),   # the example in Salesforce's documentation
    ("003000000000000", "003000000000000AAA"),   # no capitals: every chunk is A
    ("ABCDEABCDEABCDE", "ABCDEABCDEABCDE555"),   # all capitals: every chunk is 5 (31)
    ("aBcDeFgHiJkLmNo", "aBcDeFgHiJkLmNoKVK"),   # capitals at 1, 3 (2 + 8 = 10: K) and at 0, 2, 4 (21: V)
])
def test_salesforce_checksum(id15, id18):
    assert salesforce_id18(id15) == id18
    assert salesforce_checksum(id15) == id18[15:]
    assert is_salesforce_id(id18) and is_salesforce_id(id15)


def test_salesforce_checksum_needs_15_characters():
    with pytest.raises(ValueError, match="15-character"):
        salesforce_checksum("001")


def test_salesforce_normalize():
    assert salesforce_normalize("001A0000006Vm9r") == "001A0000006Vm9rIAC"   # 15 -> 18
    assert salesforce_normalize("001a0000006vm9riac") == "001A0000006Vm9rIAC"  # 18 in the wrong case
    assert salesforce_normalize("001A0000006VM9RIAC") == "001A0000006Vm9rIAC"
    assert salesforce_normalize("001A0000006Vm9rIAC") == "001A0000006Vm9rIAC"
    for not_an_id in ("acct_1", "general", "001A0000006Vm9r!!!", "001A0000006Vm9r-AC", "001A0000006Vm9r999"):
        assert salesforce_normalize(not_an_id) == not_an_id
    # a suffix that doesn't fit the id: digits can't be capitalised, so no casing makes it right
    assert salesforce_normalize("000000000000000BAA") == "000000000000000BAA"
    assert not is_salesforce_id("001A0000006Vm9rAAA") and not is_salesforce_id("acct_1")
    assert not is_salesforce_id("001A0000006Vm9!")


# -- the ready-made id makers ---------------------------------------------------------------------------------


def _ids(maker, engine_ids, seed=0, kind="thing"):
    shape = VendorShape(ids={kind: IdKind(maker)})
    with env(flavour(Chat(), "acme", shape=shape)).run(seed=seed) as run:
        return [run.components["acme"].vendor_id(kind, e) for e in engine_ids]


def test_id_makers_have_the_vendor_formats():
    sf = _ids(salesforce_id("001"), ["acct_1", "acct_2"])
    assert all(len(i) == 18 and i.startswith("0015g00000") and is_salesforce_id(i) for i in sf)
    assert len(set(sf)) == 2
    sl = _ids(slack_style_id("C"), ["general"])[0]
    assert re.fullmatch(r"C0[A-Z0-9]{9}", sl)
    g = _ids(guid(), ["Support"])[0]
    assert uuid.UUID(g).version == 4 and str(uuid.UUID(g)) == g
    p = _ids(prefixed("cus_", 10), ["c1"])[0]
    assert re.fullmatch(r"cus_[0-9A-Za-z]{10}", p)


def test_ids_are_deterministic_per_seed():
    a = _ids(slack_style_id("U"), ["dana", "lee"], seed=1)
    assert _ids(slack_style_id("U"), ["dana", "lee"], seed=1) == a
    assert _ids(slack_style_id("U"), ["dana", "lee"], seed=2) != a
    # the kind and the component name are part of the id too
    assert _ids(slack_style_id("U"), ["dana"], seed=1, kind="other") != a[:1]


def test_a_clash_gets_another_attempt():
    def clashing(req: IdRequest) -> str:
        return f"X{req.attempt}"

    assert _ids(clashing, ["a", "b", "c", "a"]) == ["X0", "X1", "X2", "X0"]


def test_id_request_helpers():
    shape = VendorShape(ids={"t": IdKind(lambda req: f"n{req.number()}-{req.token(4, 'ab')}")})
    with env(flavour(Chat(), "acme", shape=shape)).run() as run:
        f = run.components["acme"]
        assert re.fullmatch(r"n7-[ab]{4}", f.vendor_id("t", "msg_7"))
        assert f.vendor_id("t", "general").startswith("nNone-")


def test_camel():
    assert camel("team_not_found") == "teamNotFound" and camel("x") == "x"


# -- the run's id map -----------------------------------------------------------------------------------------


class _FakeFlavour:
    name = "acme"
    _ctx = None


def test_vendor_ids_map_both_ways():
    ids = VendorIds({
        "channel": IdKind(lambda r: f"C{r.engine_id.upper()}", fields=("channel_id", "channel")),
        "msg": IdKind(lambda r: f"M{r.number()}", pattern=r"msg_\d+", vendor_pattern=r"\bM\d+\b"),
        "user": IdKind(lambda r: f"U-{r.engine_id}", normalize=lambda v: v.replace("u-", "U-")),
    })
    cx = ShapeContext(_FakeFlavour())  # type: ignore[arg-type]
    assert ids.to_vendor("channel", "general", cx) == "CGENERAL"
    assert ids.to_vendor("msg", "msg_3", cx) == "M3"
    assert ids.to_vendor("user", "dana", cx) == "U-dana"
    assert ids.to_engine("channel", "CGENERAL") == "general"
    assert ids.to_engine("msg", "CGENERAL") == "CGENERAL"  # the wrong kind: unchanged
    assert ids.to_engine(None, "u-dana") == "dana"  # normalised before the lookup
    assert ids.to_engine(None, "nothing") == "nothing"
    assert ids.lookup("M3") == ("msg", "msg_3") and ids.lookup("M9") is None
    assert ids.pairs() == {"general": "CGENERAL", "msg_3": "M3", "dana": "U-dana"}
    assert ids.pairs("msg") == {"msg_3": "M3"}
    # arguments: by field, by whole value anywhere, and inside scanned text
    args = {"channel_id": "CGENERAL", "nested": {"to": ["U-dana", "x"]}, "text": "see M3 and M4", "other": "M3 x"}
    assert ids.inbound(args, scan=("text",)) == {
        "channel_id": "general", "nested": {"to": ["dana", "x"]}, "text": "see msg_3 and M4", "other": "M3 x"}
    # results: by key and by pattern
    out = ids.outbound({"channel": "general", "id": "msg_3", "list": ["msg_4", 5, None, ""], "text": "msg_3 hi"}, cx)
    assert out == {"channel": "CGENERAL", "id": "M3", "list": ["M4", 5, None, ""], "text": "msg_3 hi"}
    assert ids.unmask("No message 'msg_3' in 'general'") == "No message 'M3' in 'CGENERAL'"
    with pytest.raises(KeyError, match="No id kind 'nope'"):
        ids.to_vendor("nope", "x", cx)


# -- a flavour with a vendor shape ---------------------------------------------------------------------------


def _shape(**kw):
    base = dict(
        ids={
            "channel": IdKind(prefixed("CH", 6), fields=("room", "id")),
            "message": IdKind(prefixed("MSG", 6), pattern=r"msg_\d+", vendor_pattern=r"\bMSG[0-9A-Za-z]{6}\b"),
            "user": IdKind(prefixed("USR", 6), fields=("person", "author", "to")),
        },
        results={
            "rooms": ResultMap(key="rooms", rename={"channel": "id", "members": None}, add={"kind": "room", "id2": "x"},
                               extra={"more": False}),
            "say": lambda r, cx: {"message_id": cx.vendor_id("message", r["id"]),
                                  "room": cx.vendor_id("channel", r["channel"]),
                                  "by": cx.vendor_id("user", r["author"]), "tool": cx.tool,
                                  "engine_tool": cx.engine_tool},
        },
        envelope=lambda r, cx: {"ok": True, "data": r},
        errors=VendorErrors(lambda code, message, err: {"error": {"code": code, "message": message}},
                            codes={"channel_not_found": "no_room", "*_person": "who",
                                   "not_a_member": ("forbidden", "Join the room first.")},
                            default="oops"),
        scan=("text",),
    )
    base.update(kw)
    return VendorShape(**base)


MAP = {
    "rooms": "list_channels",
    "say": ("post_message", {"room": "channel"}),
    "history": ("read_channel", {"room": "channel"}),
    "dm": ("send_dm", {"person": "to"}),
}


def acme(**kw):
    return flavour(Chat(["general", "ops"], members={"ops": ["lee"]}), "acme", map=MAP,
                   hide=["list_people", "read_dms"], shape=kw.pop("shape", _shape()), **kw)


def test_results_ids_and_envelope():
    dana = Human("Dana", handle="dana")
    f = acme()
    with env(f, humans=[dana]).run(seed=4) as run:
        f = run.components["acme"]
        rooms = run.call("acme_rooms")
        assert rooms["ok"] is True and rooms["data"]["more"] is False
        listed = rooms["data"]["rooms"]
        assert [r["kind"] for r in listed] == ["room"] and "members" not in listed[0]
        room = listed[0]["id"]
        assert room.startswith("CH") and room == f.vendor_id("channel", "general")
        said = run.call("acme_say", {"room": room, "text": "hi @dana"})["data"]
        assert said["tool"] == "say" and said["engine_tool"] == "post_message"
        assert said["room"] == room and said["by"] == f.vendor_id("user", "agent")
        # tools without a result function get their ids mapped by field and pattern
        history = run.call("acme_history", {"room": room})["data"]
        assert history[0]["id"] == said["message_id"] and history[0]["author"] == said["by"]
        assert history[0]["channel"] == "general"  # not an id field of any kind, and no pattern
        dm = run.call("acme_dm", {"person": f.vendor_id("user", "dana"), "text": "psst"})["data"]
        assert dm["to"] == f.vendor_id("user", "dana")
        # engine ids and names still work as input
        assert run.call("acme_history", {"room": "general"})["data"][0]["text"] == "hi @dana"
        assert f.engine_id(room) == "general" and f.engine_id(room, "user") == room
        # state and the action log keep the engine's view
        assert run["acme"].messages.first().channel == "general"
        logged = run.actions.where(op="say").first()
        assert logged.args == {"room": room, "text": "hi @dana"}
        assert logged.result["channel"] == "general" and logged.result["id"] == "msg_1"


def test_scanned_text_and_mentions():
    dana = Human("Dana", handle="dana")
    f = acme()
    with env(f, humans=[dana]).run() as run:
        f = run.components["acme"]
        first = run.call("acme_say", {"room": "general", "text": "first"})["data"]["message_id"]
        run.call("acme_say", {"room": "general", "text": f"re {first} @dana"})
        assert run["acme"].messages.where(id="msg_2").first().text == "re msg_1 @dana"


def test_errors_get_the_vendor_body():
    f = acme()
    with env(f, humans=[Human("Lee", handle="lee")]).run() as run:
        f = run.components["acme"]
        r = run.handle("acme_say", {"room": "nowhere", "text": "x"})
        assert r.is_error and json.loads(r.content) == {
            "error": {"code": "no_room", "message": "No channel 'nowhere'. Use list_channels to see your channels."}}
        with pytest.raises(ToolError) as e:
            run.call("acme_dm", {"person": "ghost", "text": "x"})
        assert e.value.code == "who" and e.value.engine_code == "unknown_person"
        with pytest.raises(ToolError) as e:
            run.call("acme_say", {"room": "ops", "text": "x"})
        assert (e.value.code, e.value.message) == ("forbidden", "Join the room first.")
        assert e.value.body == {"error": {"code": "forbidden", "message": "Join the room first."}}
        with pytest.raises(ToolError) as e:
            run.call("acme_say", {"room": "general", "text": "  "})
        assert e.value.code == "oops" and e.value.engine_code == "empty_message"  # the default code
        with pytest.raises(ToolError) as e:
            run.call("acme_say", {"text": "x"})  # argument errors from the flavour itself
        assert e.value.code == "oops" and "room: Field required" in e.value.message
        with pytest.raises(ToolError) as e:
            f.call("nope", {})
        assert e.value.code == "oops" and e.value.engine_code == "unknown_tool"
        # the log keeps the engine's codes
        assert [a.error.split(":")[0] for a in run.actions.where(component="acme") if a.error] == [
            "channel_not_found", "unknown_person", "not_a_member", "empty_message", "invalid_arguments", "unknown_tool"]


@pytest.mark.parametrize("default, expected", [(None, "empty_message"), (str.upper, "EMPTY_MESSAGE")])
def test_default_error_codes(default, expected):
    shape = _shape(errors=VendorErrors(lambda c, m, e: [c], default=default), envelope=None)
    with env(acme(shape=shape)).run() as run:
        r = run.handle("acme_say", {"room": "general", "text": " "})
        assert json.loads(r.content) == [expected]
        assert run.call("acme_rooms")["more"] is False  # no envelope


def test_a_shape_without_errors_keeps_the_engine_error_body():
    shape = VendorShape(ids={"channel": IdKind(prefixed("CH"), fields=("room",))})
    f = acme(shape=shape)
    with env(f).run() as run:
        f = run.components["acme"]
        room = f.vendor_id("channel", "ops")
        r = run.handle("acme_history", {"room": room})
        # the message names the vendor id the agent knows, not the engine's
        assert json.loads(r.content) == {"error": "not_a_member", "message": f"You are not a member of '{room}'."}


def test_people_use_engine_tools_and_see_engine_results():
    seen = []
    lee = Human("Lee", handle="lee", behaviour=Scripted(latency=(1, 1)).on(
        on_event("chat.message", channel="general"),
        lambda ctx: seen.append(ctx.call("acme", "post_message", channel="general", text="ack"))))
    f = acme()
    with env(f, humans=[lee]).run() as run:
        f = run.components["acme"]
        run.call("acme_say", {"room": f.vendor_id("channel", "general"), "text": "hello"})
        waited = run.call("world_wait", {"minutes": 1})
        assert seen[0]["channel"] == "general" and seen[0]["id"] == "msg_2"  # the engine's result
        assert any("Lee posted in acme #general: ack" in n for n in waited["notifications"])
        # notify() understands the agent's action although it used vendor ids
        agent_action = run.actions.where(op="say").first()
        assert f.notify(agent_action, "lee") == "Agent posted in acme #general: hello"
        assert f._engine_action(agent_action).args == {"channel": "general", "text": "hello"}


def test_ids_are_per_run_stable_across_resets_and_deterministic():
    f = acme()
    with env(f).run(seed=9) as run:
        comp = run.components["acme"]
        room = comp.vendor_id("channel", "general")
        snap = comp.snapshot()
        run.call("acme_say", {"room": room, "text": "x"})
        comp.restore(snap)
        run.reset()
        assert comp.vendor_id("channel", "general") == room
        assert run.call("acme_say", {"room": room, "text": "y"})["data"]["room"] == room
    with env(f).run(seed=9) as run:
        assert run.components["acme"].vendor_id("channel", "general") == room
    with env(f).run(seed=10) as run:
        assert run.components["acme"].vendor_id("channel", "general") != room


def test_tools_added_to_the_flavour_get_ids_and_envelope():
    f = acme()

    @f.tool
    def room_topic(s: State, room: str) -> dict:
        """Get a room's topic and its id."""
        from agentfixture.components.chat import Channel

        ch = s.require(Channel, room)
        return {"room": ch.id, "topic": ch.topic}

    with env(f).run() as run:

        f = run.components["acme"]
        room = f.vendor_id("channel", "general")
        assert run.call("acme_room_topic", {"room": room}) == {"ok": True, "data": {"room": room, "topic": ""}}
        r = run.handle("acme_room_topic", {"room": "zzz"})
        assert json.loads(r.content)["error"]["code"] == "no_room"


def test_vendor_id_needs_a_running_flavour():
    with pytest.raises(RuntimeError, match="isn't running"):
        acme().vendor_id("channel", "general")


def test_shape_mistakes_are_caught_when_the_flavour_is_built():
    with pytest.raises(ValueError, match="shape.results names tools this flavour doesn't offer: nope"):
        acme(shape=_shape(results={"nope": ResultMap()}))
    with pytest.raises(TypeError, match="shape must be a VendorShape"):
        acme(shape={"ids": {}})


def test_without_a_shape_nothing_changes():
    f = flavour(Chat(), "acme", map={"say": ToolMap("post_message")})
    assert f.shape is None
    with env(f).run() as run:
        f = run.components["acme"]
        assert run.call("acme_say", {"channel": "general", "text": "x"})["id"] == "msg_1"
        r = run.handle("acme_say", {"channel": "nope", "text": "x"})
        assert json.loads(r.content)["error"] == "channel_not_found"


def test_tool_error_payload():
    e = ToolError("bad", "Bad thing", field="x")
    assert e.payload() == {"error": "bad", "message": "Bad thing", "details": {"field": "x"}}
    assert e.engine_code == "bad" and e.body is None
    e.body = [{"errorCode": "BAD"}]
    assert e.payload() == [{"errorCode": "BAD"}]


def test_shape_context_time_without_a_run():
    cx = ShapeContext(acme())
    assert cx.iso(1.5) == "2026-01-05T09:00:01.500Z" and cx.iso(0) == "2026-01-05T09:00:00Z"
    assert cx.seed == 0 and cx.people == {} and cx.who == "agent"
    assert isinstance(acme(), Flavour)


def test_context_helpers_and_result_map_edge_cases():
    f = acme()
    with env(f).run() as run:
        comp = run.components["acme"]
        cx = ShapeContext(comp, "rooms")
        assert cx.vendor_id("channel", None) is None and cx.vendor_id("channel", "") == ""
        room = cx.vendor_id("channel", "general")
        assert cx.engine_id("channel", room) == "general" and cx.engine_id(None, "zzz") == "zzz"
        plain = ResultMap()
        assert plain(["msg_1", 3], cx) == [comp.vendor_id("message", "msg_1"), 3]
        assert plain({"room": "general"}, cx) == {"room": room}


def test_an_error_that_already_has_a_vendor_body_is_kept():
    f = acme()

    @f.tool
    def explode(s: State) -> dict:
        """Always fails with a vendor-shaped error."""
        err = ToolError("teapot", "I'm a teapot")
        err.body = {"custom": True}
        raise err

    with env(f).run() as run:
        r = run.handle("acme_explode", {})
        assert r.is_error and json.loads(r.content) == {"custom": True}
