import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.components import Chat, Email
from agentfixture.humans import LLM, at, dm, mentioned, reply


def test_world_wait_moves_clock_and_reports_activity():
    bob = Human("Bob Lee", behaviour=Scripted(latency=60).on(mentioned(), reply("on it")))
    env = Env.builder("t").with_(Chat(["ops"])).with_humans(bob).tick(1).build()
    with env.run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@bob can you check?"})
        out = run.call("world_wait", {"minutes": 2})
        assert any("on it" in n for n in out["notifications"])
        assert run.clock.now >= 120
        msgs = run["chat"].messages.where(author="bob")
        assert msgs.count() == 1 and msgs.first().channel == "ops"


def test_humans_dont_trigger_themselves_and_once_works():
    a = Human("Ann", behaviour=Scripted(latency=5).on(dm(), reply("pong"), once=True))
    env = Env.builder("t").with_(Chat()).with_humans(a).build()
    with env.run() as run:
        run.call("chat_send_dm", {"to": "ann", "text": "ping"})
        run.call("chat_send_dm", {"to": "ann", "text": "ping again"})
        run.run_until_idle()
        assert run["chat"].messages.where(author="ann").count() == 1


def test_timed_actions_and_email_reply():
    c = Human("Cy", email="cy@example.test", behaviour=Scripted(latency=30)
              .on(at(10), lambda ctx: ctx.send_email("agent@example.test", "Hello", "Question?"))
              .on(__import__("agentfixture.humans", fromlist=["email"]).email(), reply("thanks"), once=True))
    env = Env.builder("t").with_(Email()).with_humans(c).build()
    with env.run() as run:
        run.call("world_wait", {"minutes": 1})
        inbox = run.call("email_list_inbox")
        assert inbox[0]["subject"] == "Hello"
        run.call("email_send_email", {"to": "cy@example.test", "subject": "Re: Hello", "body": "Answer"})
        run.run_until_idle()
        assert run.call("email_list_inbox")[0]["subject"] == "Re: Hello"


def test_llm_human_sees_only_their_world():
    prompts = []

    def fake_model(prompt: str) -> str:
        prompts.append(prompt)
        return "Sure, approved."

    lead = Human("Lia", role="Lead", behaviour=LLM(fake_model, persona="terse", latency=10))
    chat = Chat(["public", "secret"], members={"public": ["agent", "lia"], "secret": ["agent"]})
    env = Env.builder("t").with_(chat).with_humans(lead).build()
    with env.run() as run:
        run.call("chat_post_message", {"channel": "secret", "text": "the password is hunter2"})
        run.call("chat_post_message", {"channel": "public", "text": "@lia ok to refund $50?"})
        run.run_until_idle()
        assert run["chat"].messages.where(author="lia").first().text == "Sure, approved."
        assert "hunter2" not in prompts[0] and "terse" in prompts[0]


def test_membership_enforced():
    chat = Chat(["a", "b"], members={"b": ["someone"]})
    with Env.builder("t").with_(chat).build().run() as run:
        assert [c["channel"] for c in run.call("chat_list_channels")] == ["a"]
        assert run.handle("chat_post_message", {"channel": "b", "text": "hi"}).is_error


def test_checks_and_report():
    with Env.builder("t").with_(Chat()).build().run() as run:
        run.call("chat_post_message", {"channel": "general", "text": "hello"})
        run.check(True, "always")
        run.check(lambda: run["chat"].messages.count() == 2, "deferred")
        run.check(lambda: 1 / 0, "broken")
        rep = run.report()
        assert [c.status for c in rep.checks] == ["pass", "fail", "error"]
        assert not rep.passed
        text = str(rep)
        assert "1/3 passed" in text and "chat.post_message" in text
        assert rep.to_dict()["checks"][0]["name"] == "always"


def test_save_jsonl(tmp_path):
    import json

    with Env.builder("t").with_(Chat()).build().run() as run:
        run.call("chat_post_message", {"channel": "general", "text": "hello"})
        run.check(True, "ok")
        path = run.save(tmp_path / "run.jsonl")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert lines[0]["type"] == "run" and lines[0]["components"] == {"chat": "chat"}
    assert any(r["type"] == "action" and r["op"] == "post_message" for r in lines)
    assert lines[-1]["type"] == "check"


def test_tool_formats():
    with Env.builder("t").with_(Chat()).build().run() as run:
        oa = run.tools(format="openai")
        assert oa[0]["type"] == "function" and "parameters" in oa[0]["function"]
        assert all(len(t["name"]) <= 64 for t in run.tools())
        with pytest.raises(ValueError):
            run.tools(format="nope")


def test_unknown_tool():
    with Env.builder("t").with_(Chat()).build().run() as run:
        res = run.handle("nope_tool", {})
        assert res.is_error and "unknown_tool" in res.content
