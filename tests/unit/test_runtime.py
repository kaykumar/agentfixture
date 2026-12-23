"""Env, Run, reports and the guard: the paths the main tests don't take."""

import socket
import warnings
from datetime import datetime, timezone

import pytest

from agentfixture import EgressBlocked, Env, Human, ProductionCredentialsError, Scripted
from agentfixture.components import Chat, Email
from agentfixture.guard import EgressGuard
from agentfixture.humans import Behaviour, mentioned, reply
from agentfixture.report import CheckResult, Report, fmt_t
from agentfixture.sdk import Component, State, ToolError, tool
from agentfixture.spec import Action, Event, actor_handle


def chat_env(**humans):
    return Env.builder("t").with_(Chat(["ops"])).with_humans(*humans.values()).build()


# -- builder and env ---------------------------------------------------------


def test_builder_options():
    start = datetime(2030, 3, 1, 8, 0, tzinfo=timezone.utc)
    env = (Env.builder("b").with_(Chat()).agent("Ada", role="Support bot", email="ada@acme.test")
           .credentials("off").tick(10).starting_at(start).build())
    assert env.agent.name == "Ada" and env.agent.email == "ada@acme.test"
    assert env.tick == 10 and repr(env) == "<Env 'b' components=['chat'] humans=[]>"
    with env.run() as run:
        assert run.call("world_time")["now"].startswith("2030-03-01T08:00")
        run.call("chat_list_channels")
        assert run.clock.now == 10
    with pytest.raises(ValueError):
        Env.builder().agent(handle="bot")
    with pytest.raises(ValueError):
        Env.builder().credentials("loud")


def test_duplicate_handles_rejected():
    with pytest.raises(ValueError, match="handle"):
        Env.builder().with_humans(Human("Sam A"), Human("Sam B")).build()
    with pytest.raises(ValueError, match="handle"):
        Env.builder().with_humans(Human("Agent Smith", handle="agent")).build()


def test_tool_names_over_64_chars_rejected():
    class Wide(Component):
        """A low-level component whose tool names don't come from the SDK."""

        def tool_names(self) -> list[str]:
            return ["t" * 60]

    c = Wide("wide")
    with pytest.raises(ValueError, match="longer than 64"):
        Env.builder().with_(c).build().run()


# -- run lifecycle -----------------------------------------------------------


def test_call_before_start_and_double_start():
    run = chat_env().run()
    with pytest.raises(RuntimeError):
        run.call("chat_list_channels")
    assert run.start() is run and run.start() is run
    run.stop()
    run.stop()


def test_failed_start_uninstalls_the_guard():
    def broken_seed(s: State) -> None:
        raise RuntimeError("bad seed")

    env = Env.builder("t").with_(Component("x", seed=broken_seed)).deny_egress().build()
    with pytest.raises(RuntimeError, match="bad seed"):
        env.run().start()
    assert EgressGuard._active is None


def test_world_wait_arguments():
    with chat_env().run() as run:
        with pytest.raises(ToolError) as e:
            run.call("world_wait", {"minutes": "soon"})
        assert e.value.code == "invalid_arguments"
        assert run.call("world_wait", {"minutes": -5})["waited_minutes"] == 0
        assert run.call("world_wait", {"minutes": 99999})["waited_minutes"] == 1440
        assert run.handle("world_time").content.startswith("{")


def test_handle_returns_strings_unchanged():
    c = Component("echo")

    @c.tool
    def say(s: State, text: str) -> str:
        """Echo the text back."""
        return text

    with Env.builder("t").with_(c).build().run() as run:
        assert run.handle("echo_say", {"text": "plain"}).content == "plain"


def test_call_as_and_find_component():
    with chat_env().run() as run:
        with pytest.raises(KeyError):
            run.call_as("system", "nope", "post_message")
        assert run.find_component("chat").name == "chat"
        with pytest.raises(LookupError):
            run.find_component("email")


def test_broken_scheduled_action_and_behaviour_are_logged():
    class Explodes(Behaviour):
        def observe(self, human, event, run):
            raise RuntimeError("observer bug")

    bob = Human("Bob", behaviour=Scripted(latency=1).on(mentioned(), lambda ctx: 1 / 0))
    eve = Human("Eve", behaviour=Explodes())
    with chat_env(bob=bob, eve=eve).run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@bob hi"})
        run.run_until_idle()
        ops = {a.op for a in run.log if a.component == "world"}
        assert {"behaviour_failed", "scheduled_action_failed"} <= ops


def test_tool_error_in_scheduled_action_is_swallowed():
    bob = Human("Bob", behaviour=Scripted(latency=1).on(mentioned(), lambda ctx: ctx.post("nowhere", "hi")))
    with chat_env(bob=bob).run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@bob hi"})
        run.run_until_idle()
        failed = run.actions.where(actor="human:bob").first()
        assert failed.error.startswith("channel_not_found")
        assert not run.actions.where(op="scheduled_action_failed").exists()


def test_run_until_idle_respects_the_limit():
    bob = Human("Bob", behaviour=Scripted(latency=3600).on(mentioned(), reply("late")))
    with chat_env(bob=bob).run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@bob hi"})
        run.run_until_idle(max_minutes=10)
        assert run["chat"].messages.where(author="bob").count() == 0
        run.run_until_idle()
        assert run["chat"].messages.where(author="bob").count() == 1


def test_reset_restarts_people_and_clock():
    bob = Human("Bob", behaviour=Scripted(latency=1).on(mentioned(), reply("yo"), once=True))
    with chat_env(bob=bob).run() as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@bob hi"})
        run.run_until_idle()
        run.check(True, "first trial")
        run.reset()
        assert run.log[-1].op == "run_reset" and not run.report().checks
        run.call("chat_post_message", {"channel": "ops", "text": "@bob again"})
        run.run_until_idle()
        assert run["chat"].messages.where(author="bob").count() == 1  # once=True was reset


def test_credentials_warn_mode(monkeypatch):
    monkeypatch.setenv("GH", "ghp_" + "x" * 36)
    with pytest.warns(UserWarning, match="GH"):
        run = chat_env().run().start()
    assert {"kind": "production_credentials", "variable": "GH", "looks_like": "GitHub token", "t": 0.0} in run.findings
    assert "GH looks like a GitHub token" in str(run.report())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Env.builder("t").with_(Chat()).credentials("warn", allow=["GH"]).build().run().start()
    assert not any("GH (GitHub token)" in str(w.message) for w in caught)


def test_credentials_error_mode_cleans_up(monkeypatch):
    monkeypatch.setenv("AWS", "AKIA" + "Z" * 16)
    env = Env.builder("t").with_(Chat()).credentials("error").deny_egress().build()
    with pytest.raises(ProductionCredentialsError):
        env.run().start()
    assert EgressGuard._active is None


# -- reports ---------------------------------------------------------------


def test_fmt_t_and_actor_handle():
    assert fmt_t(5) == "00:05" and fmt_t(3725) == "1:02:05"
    assert actor_handle("human:priya") == "priya" and actor_handle("agent") == "agent"


def test_report_rendering():
    actions = [
        Action(1, 0, "world", "run_started", {}, actor="system"),
        Action(2, 3, "chat", "read_channel", {"channel": "ops"}),
        Action(3, 4, "chat", "post_message", {"text": "x" * 200}, mutating=True, actor="human:bob"),
        Action(4, 5, "pay", "refund", {}, error="invalid_amount: no"),
        Action(5, 6, "guard", "egress_blocked", {"host": "h"}, actor="guard"),
    ]
    rep = Report("e", 1, datetime(2026, 1, 5), 4000, [CheckResult("a", "pass"), CheckResult("b", "error", detail="why")],
                 actions, [{"kind": "egress_blocked", "host": "h", "port": 443, "t": 6}], {"bob": "Bob Lee", "agent": "Agent"})
    text = str(rep)
    assert "1:06:40 simulated" in text and "1/2 passed, 1 errored" in text and "(why)" in text
    assert "blocked outbound connection to h:443" in text and "Bob Lee" in text and "↳ invalid_amount" in text
    assert "…" in text and "run_started" not in text
    quiet = rep.timeline(include_reads=False)
    assert len(quiet) == 2 and not any("read_channel" in line for line in quiet)
    assert not rep.passed and rep.counts() == {"pass": 1, "fail": 0, "error": 1}
    assert rep.to_dict()["actions"][1]["op"] == "read_channel"


def test_event_attribute_access():
    e = Event("chat.message", "chat", {"channel": "ops"}, 0.0, "agent")
    assert e.channel == "ops"
    with pytest.raises(AttributeError):
        _ = e.nothing


# -- guard ---------------------------------------------------------------------


def test_guard_paths():
    blocked = []
    g = EgressGuard(["ok.test"], lambda h, p: blocked.append((h, p)))
    assert g.host_allowed(None) and g.host_allowed("") and g.host_allowed("::1") and g.host_allowed("OK.test.")
    assert not g.host_allowed("evil.test")
    g.uninstall()  # not installed: no-op
    g.install()
    try:
        with pytest.raises(RuntimeError, match="already active"):
            EgressGuard([], lambda h, p: None).install()
        with pytest.raises(EgressBlocked):
            socket.getaddrinfo(b"evil.test", 80)
        assert socket.getaddrinfo("localhost", 80)
        s = socket.socket()
        try:
            with pytest.raises(EgressBlocked):
                s.connect_ex(("10.255.255.1", 80))
        finally:
            s.close()
    finally:
        g.uninstall()
    assert [h for h, _ in blocked] == ["evil.test", "10.255.255.1"]


def test_guard_learns_ips_of_allowed_hosts(monkeypatch):
    g = EgressGuard(["api.model.test"], lambda h, p: None)
    fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: fake)
    g.install()
    try:
        assert socket.getaddrinfo("api.model.test", 443) == fake
        assert g.host_allowed("203.0.113.7")
    finally:
        g.uninstall()


def test_email_component_used_with_humans_and_tick():
    # agent's mailbox address comes from the component, people's from their Human
    cy = Human("Cy", email="cy@example.test")
    with Env.builder("t").with_(Email("me@acme.test")).with_humans(cy).build().run() as run:
        sent = run.call("email_send_email", {"to": "CY@example.test ", "subject": "s", "body": "b"})
        assert sent["from"] == "me@acme.test" and sent["to"] == "cy@example.test"


class _Counter(Component):
    """Counts calls."""

    name = "counter"

    @tool
    def ping(self, s: State) -> int:
        """Return how many seconds have passed."""
        return int(s.now)


def test_tick_moves_time_per_agent_call():
    with Env.builder("t").with_(_Counter()).tick(5).build().run() as run:
        assert [run.call("counter_ping") for _ in range(3)] == [5, 10, 15]
