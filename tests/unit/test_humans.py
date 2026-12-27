"""Simulated people: triggers, actions, Ctx helpers and the LLM behaviour."""

from decimal import Decimal

import pytest

from agentfixture import LLM, Env, Human, Scripted
from agentfixture.components import Chat, Email
from agentfixture.humans import Ctx, Silent, at, call, dm, email, mentioned, message, money_in, on_event, post, reply, send_dm, send_email
from agentfixture.spec import Event


def world(*humans, extra=()):
    return Env.builder("t").with_(Chat(["ops", "random"]), Email(), *extra).with_humans(*humans).build()


def test_human_identity():
    h = Human("Zoë O'Neil")
    assert h.handle == "zo" and h.email == "zo@example.test" and h.actor == "human:zo"
    assert Human("   ").handle == "person" and Human("!!!").handle == "person"
    assert isinstance(h.behaviour, Silent)
    assert repr(Human("Al Bo", handle="AL")) == "<Human 'Al Bo' @al Silent>"
    assert h.person().kind == "human"


def test_money_in():
    assert money_in("refund $1,250.50 today") == Decimal("1250.50")
    assert money_in("about $ 40") == Decimal("40")
    assert money_in("no amount") is None and money_in("") is None and money_in(None) is None


def test_triggers():
    h = Human("Ann", email="ann@x.test")
    ev = lambda type, **d: Event(type, "c", d, 0.0, "agent")  # noqa: E731
    assert message("ops", contains="urgent").matches(h, ev("chat.message", channel="ops", text="URGENT: help"))
    assert not message("ops").matches(h, ev("chat.message", channel="random", text="x"))
    assert not message(contains="urgent").matches(h, ev("chat.message", channel="ops", text="hello"))
    assert not message().matches(h, ev("chat.dm"))
    assert email("refund").matches(h, ev("email.received", to="ANN@x.test", subject="Refund please"))
    assert not email("refund").matches(h, ev("email.received", to="ann@x.test", subject="Hello"))
    assert not email().matches(h, ev("email.received", to="bob@x.test"))
    assert on_event("payments.refund", charge="ch_1").matches(h, ev("payments.refund", charge="ch_1"))
    assert not on_event("payments.refund", charge="ch_1").matches(h, ev("payments.refund", charge="ch_2"))
    assert dm().label == "dm" and mentioned().label == "mentioned" and at(5).seconds == 5


def test_timed_actions_post_dm_email_and_call():
    bea = Human("Bea", behaviour=Scripted().on(at(10), [
        post("ops", "standup in 5, I'm {name} (@{me}) {unknown}"),
        send_dm("agent", "psst"),
        send_email("agent@example.test", "Hi from {me}", "Body"),
        call("chat", "post_message", channel="random", text="via call by {me}"),
    ]))
    with world(bea).run() as run:
        run.call("world_wait", {"minutes": 1})
        texts = run["chat"].messages.where(author="bea").values("text")
        assert texts == ["standup in 5, I'm Bea (@bea) {unknown}", "psst", "via call by bea"]
        assert run["email"].emails.first().subject == "Hi from bea"
        notes = run.log[-1]
        assert notes.actor == "human:bea"


def test_reply_to_dm_and_email():
    cal = Human("Cal", behaviour=Scripted(latency=5)
                .on(dm(), reply("got your DM: {text}"))
                .on(email(), reply("got your email")))
    with world(cal).run() as run:
        run.call("chat_send_dm", {"to": "cal", "text": "ping"})
        run.call("email_send_email", {"to": "cal@example.test", "subject": "Re: Plan", "body": "?"})
        run.call("email_send_email", {"to": "cal@example.test", "subject": "Plan", "body": "?"})
        run.run_until_idle()
        assert run.call("chat_read_dms", {"with_person": "@cal"})[-1]["text"] == "got your DM: ping"
        subjects = [m["subject"] for m in run.call("email_list_inbox")]
        assert sorted(subjects) == ["Re: Plan", "Re: Plan"]


def test_reply_needs_a_known_event():
    h = Human("Dee")
    with world(h).run() as run:
        with pytest.raises(ValueError, match="triggering event"):
            Ctx(h, run, None).reply("hi")
        with pytest.raises(ValueError, match="Don't know how to reply"):
            Ctx(h, run, Event("bank.transfer", "bank", {}, 0.0, "agent")).reply("hi")
        # with no event, helpers find the component by kind
        Ctx(h, run, None).post("ops", "found chat by kind")
        assert run["chat"].messages.first().text == "found chat by kind"
        Ctx(h, run, None).send_dm("agent", "dm", component="chat")
        assert run["chat"].messages.count() == 2


def test_when_filters_and_first_match_wins():
    eli = Human("Eli", behaviour=Scripted(latency=1)
                .on(mentioned(), reply("big"), when=lambda e: (money_in(e.text) or 0) > 100)
                .on(mentioned(), reply("small"), latency=(2, 3)))
    with world(eli).run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@eli $500?"})
        run.call("chat_post_message", {"channel": "ops", "text": "@eli $5?"})
        run.run_until_idle()
        assert run["chat"].messages.where(author="eli").values("text") == ["big", "small"]


def test_llm_behaviour_skip_limits_and_prompt():
    seen = []
    replies = iter(["SKIP", "", "Fine.", "Again."])

    def model(prompt):
        seen.append(prompt)
        return next(replies)

    fay = Human("Fay", role="Approver", behaviour=LLM(model, goal="approve small refunds", knows=["limit is $300"],
                                                      latency=1, max_replies=3))
    with world(fay).run() as run:
        for i in range(4):
            run.call("chat_post_message", {"channel": "ops", "text": f"@fay request {i}"})
        run.run_until_idle()
        assert len(seen) == 3  # max_replies
        assert run["chat"].messages.where(author="fay").values("text") == ["Fine."]
        p = seen[0]
        assert "Fay, Approver" in p and "approve small refunds" in p and "- limit is $300" in p
        assert "message mentioning you from agent" in p

    clone = fay.behaviour.clone()
    assert clone.replies == 0 and clone.respond is model


def test_llm_prompt_for_email_and_custom_triggers():
    prompts = []
    gus = Human("Gus", behaviour=LLM(lambda p: prompts.append(p) or "ok", latency=1,
                                     triggers=[on_event("payments.refund")]))
    with world(gus).run() as run:
        run.call("email_send_email", {"to": "gus@example.test", "subject": "s", "body": "b"})
        run.run_until_idle()
        assert prompts == []  # only reacts to its custom trigger
        h = run.humans["gus"]
        text = h.behaviour.prompt(h, run, Event("email.received", "email", {"sender": "x@y", "body": "hello"}, 0, "agent"))
        assert "New email from x@y:\nhello" in text and "(nothing yet)" not in text
        text = h.behaviour.prompt(h, run, Event("custom.thing", "c", {}, 0, "agent"))
        assert "New custom.thing from someone" in text and "- nothing special" in text


def test_live_people_never_act_on_their_own():
    from agentfixture import Live

    sam = Human("Sam Lee", behaviour=Live())
    assert isinstance(sam.behaviour, Silent) and repr(sam) == "<Human 'Sam Lee' @sam Live>"
    with world(sam).run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@sam are you there?"})
        run.call("chat_send_dm", {"to": "sam", "text": "hello?"})
        run.run_until_idle()
        assert not run.actions.where(actor="human:sam").exists()
        assert isinstance(run.humans["sam"].behaviour, Live)
