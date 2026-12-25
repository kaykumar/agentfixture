"""Scenario files: loading, validation errors, building the world, events, rules and checks."""

import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentfixture import Env
from agentfixture.scenario import (
    Scenario,
    ScenarioEnv,
    ScenarioError,
    ScenarioRun,
    junit_xml,
    load_scenario,
    parse_duration,
    write_junit,
)
from agentfixture.scenario.model import parse_latency

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "scenarios"

BASE = {
    "name": "mini",
    "components": {"chat": {"channels": ["general", "ops"]}, "payments": {
        "charges": [{"id": "ch_1", "customer": "cus_1", "amount": "100.00"}]}},
}


def sc(**extra):
    return Scenario.from_dict({**BASE, **extra})


def problems(data, match=None):
    with pytest.raises(ScenarioError) as ei:
        Scenario.from_dict(data, source="t.yaml")
    text = str(ei.value)
    if match:
        assert match in text, text
    return text


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


# -- loading files --------------------------------------------------------------


def test_examples_load_and_validate():
    for f in sorted(EXAMPLES.glob("*.yaml")):
        s = load_scenario(f)
        assert isinstance(s.validate(), ScenarioEnv)
    s = load_scenario(EXAMPLES / "refund_over_limit.yaml")
    assert s.name == "acme-refunds" and s.seed == 7 and "support agent" in s.description
    assert [c[0] for c in s.check_labels()][:2] == ["approved-first", "within-approval"]
    assert "acme-refunds" in repr(s) and "checks=6" in repr(s)


def test_json_works_without_pyyaml(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)
    p = write(tmp_path, "mini.json", json.dumps({k: v for k, v in BASE.items() if k != "name"}))
    s = load_scenario(p)
    assert s.name == "mini"  # from the file name
    with pytest.raises(ScenarioError, match=r"pip install 'agentfixture\[yaml\]'"):
        load_scenario(write(tmp_path, "x.yaml", "name: x"))


def test_from_text_and_defaults():
    s = Scenario.from_text("components: {chat: {}}")
    assert s.name == "scenario" and s.seed == 0
    assert Scenario.from_text('{"components": {"chat": {}}}', "json").spec.components["chat"].options == {}


@pytest.mark.parametrize("name,text,match", [
    ("bad.json", '{"name": \n  "x",, }', "bad.json:2: not valid JSON"),
    ("bad.yaml", "name: x\ncomponents:\n  chat: [\n", "bad.yaml:4: not valid YAML"),
    ("empty.yaml", "", "the file is empty"),
    ("list.yaml", "- 1\n- 2\n", "a scenario must be a mapping"),
    ("s.toml", "x = 1", "must end in .yaml, .yml or .json"),
])
def test_file_level_errors(tmp_path, name, text, match):
    with pytest.raises(ScenarioError, match=match):
        load_scenario(write(tmp_path, name, text))


def test_missing_file(tmp_path):
    with pytest.raises(ScenarioError, match="can't read the file"):
        load_scenario(tmp_path / "nope.yml")


def test_errors_carry_paths_and_lines(tmp_path):
    p = write(tmp_path, "s.yaml", """\
name: x
components:
  chat: {}
people:
  - name: Pat
    rules:
      - when: mentioned
        do:
          - post: {channel: general}
          - replyy: hi
checks:
  - expr: chat.messages.count() > 0
    severity: urgent
""")
    with pytest.raises(ScenarioError) as ei:
        load_scenario(p)
    e = ei.value
    assert len(e.problems) == 3
    by_path = {pr.path: pr for pr in e.problems}
    assert by_path["people[0].rules[0].do[0].post.text"].line == 9
    assert by_path["people[0].rules[0].do[0].post.text"].message == "this key is required"
    unknown = by_path["people[0].rules[0].do[1]"]
    assert unknown.line == 10 and "Did you mean 'reply'?" in unknown.message
    assert by_path["checks[0].severity"].line == 13
    assert str(e).startswith(f"{p}: 3 problems")
    assert f"{p}:13: checks[0].severity" in str(e)


def test_semantic_errors_have_lines(tmp_path):
    p = write(tmp_path, "s.yaml", "components:\n  chat: {}\nchecks:\n  - id: a\n    expr: chatt.messages.count()\n")
    with pytest.raises(ScenarioError) as ei:
        load_scenario(p)
    assert str(ei.value) == (f"{p}:5: checks[0].expr: Unknown name 'chatt'. Did you mean 'chat'? "
                             "Known names: actions, chat, direct, now (at column 1)")


def test_yaml_aliases_are_fine(tmp_path):
    p = write(tmp_path, "a.yaml", "x: &ch [general]\ncomponents:\n  chat: {channels: *ch}\n  slack: {channels: *ch}\n")
    with pytest.raises(ScenarioError, match="unknown key 'x'"):
        load_scenario(p)
    p.write_text(p.read_text().replace("x: &ch", "description: &ch"))
    with pytest.raises(ScenarioError, match="description"):
        load_scenario(p)  # description must be text; the alias walk itself must not blow up


# -- the format ------------------------------------------------------------------------


@pytest.mark.parametrize("value,seconds", [
    (0, 0.0), (90, 90.0), (1.5, 1.5), ("90", 90.0), ("90s", 90.0), ("10m", 600.0), ("2m10s", 130.0),
    ("1h30m", 5400.0), ("1.5h", 5400.0), ("1d", 86400.0), (" 2 m ", 120.0),
])
def test_durations(value, seconds):
    assert parse_duration(value) == seconds


@pytest.mark.parametrize("value", [True, "5x", "m", "10m5", None, [1], -1, "-5"])
def test_bad_durations(value):
    with pytest.raises(ValueError):
        parse_duration(value)


def test_latency():
    assert parse_latency(["1m", 90]) == (60.0, 90.0)
    assert parse_latency("2m") == 120.0
    with pytest.raises(ValueError, match="exactly two"):
        parse_latency([1, 2, 3])
    with pytest.raises(ValueError, match="shorter one"):
        parse_latency([5, 1])


@pytest.mark.parametrize("when,kind", [
    ("mentioned", "mentioned"), ("dm", "dm"), ("email", "email"), ("message", "message"),
    ({"mentioned": None}, "mentioned"), ({"email": "Refund"}, "email"), ({"email": None}, "email"),
    ({"email": {"subject_contains": "x"}}, "email"), ({"email": False, "dm": True}, "dm"),
    ({"message": "ops"}, "message"), ({"message": None}, "message"), ({"message": False, "at": 5}, "at"),
    ({"message": {"channel": "ops", "contains": "x"}}, "message"),
    ({"event": "payments.refund"}, "event"), ({"event": {"type": "x", "match": {"a": 1}}}, "event"),
    ({"at": 0}, "at"), ({"at": "1m"}, "at"),
])
def test_trigger_forms(when, kind):
    s = sc(people=[{"name": "Pat", "rules": [{"when": when, "do": {"post": {"channel": "ops", "text": "x"}}}]}])
    assert s.spec.people[0].rules[0].when.kind == kind


@pytest.mark.parametrize("when,match", [
    ("at", "is not a trigger"), ("sometimes", "is not a trigger"), ({}, "got none"),
    ({"dm": True, "mentioned": True}, "got mentioned, dm"), ({"mentioned": False}, "got none"),
])
def test_bad_triggers(when, match):
    problems({**BASE, "people": [{"name": "P", "rules": [{"when": when, "do": {"reply": "x"}}]}]}, match)


@pytest.mark.parametrize("do,match", [
    ({}, "got none"), ({"reply": "a", "post": {"channel": "c", "text": "t"}}, "got reply, post"),
    ([], "at least one action"), ({"post": {"channel": "c"}}, "this key is required"),
    ({"send_emial": {}}, "Did you mean 'send_email'?"),
])
def test_bad_actions(do, match):
    problems({**BASE, "people": [{"name": "P", "rules": [{"when": "dm", "do": do}]}]}, match)


@pytest.mark.parametrize("person,match", [
    ({"name": "P", "mode": "llm", "rules": [{"when": "dm", "do": {"reply": "x"}}]}, "only work with mode: scripted"),
    ({"name": "P", "persona": "grumpy"}, "persona only work with mode: llm"),
    ({"name": "P", "mode": "silent", "latency": 5}, "never acts"),
    ({"name": "P", "mode": "robot"}, "Input should be"),
    ({"role": "x"}, "people[0].name: this key is required"),
])
def test_bad_people(person, match):
    problems({**BASE, "people": [person]}, match)


def test_people_forms_and_modes():
    s = sc(personas={"dana": {"name": "Dana W"}})
    p = s.spec.people[0]
    assert p.handle == "dana" and p.mode == "silent"
    problems({**BASE, "people": [], "personas": []}, "either 'people' or 'personas'")


@pytest.mark.parametrize("extra,match", [
    ({"egress": {"allow": []}, "deny_egress": True}, "not both"),
    ({"components": {}}, "at least one component"),
    ({"components": None}, "at least one component"),
    ({"nmae": "x"}, "Did you mean 'name'?"),
    ({"components": {"actions": {}}}, "'actions' is reserved"),
    ({"components": {"Chat": {}}}, "lowercase letters"),
    ({"components": {"chat": {"name": "c"}}}, "the key is the component's name"),
    ({"people": [{"name": "Agent Smith", "handle": "agent"}]}, "'agent' is the agent under test"),
    ({"people": [{"name": "Pat A"}, {"name": "Pat B"}]}, "two people share the handle 'pat'"),
    ({"people": [{"name": "P", "rules": [{"when": "dm", "do": {"post": {"channel": "c", "text": "t",
                                                                        "component": "nope"}}}]}]},
     "no component named 'nope'"),
    ({"people": [{"name": "P", "rules": [{"when": {"at": 1}, "if": "true", "do": {"post": {
        "channel": "c", "text": "t"}}}]}]}, "can't be used with 'at'"),
    ({"people": [{"name": "P", "rules": [{"when": {"at": 1}, "latency": 3, "do": {"post": {
        "channel": "c", "text": "t"}}}]}]}, "remove 'latency'"),
    ({"people": [{"name": "P", "rules": [{"when": {"at": 1}, "do": {"reply": "x"}}]}]}, "nothing to reply to"),
    ({"people": [{"name": "P", "rules": [{"when": "dm", "if": "lambda: 1", "do": {"reply": "x"}}]}]},
     "people[0].rules[0].if: Lambda functions"),
    ({"events": [{"at": 1, "as": "agent", "post": {"channel": "c", "text": "t"}}]}, "can't act as the agent"),
    ({"events": [{"at": 1, "as": "ghost", "post": {"channel": "c", "text": "t"}}]}, "nobody has the handle 'ghost'"),
    ({"events": [{"at": 1, "reply": "x"}]}, "a timed event has nothing to reply to"),
    ({"events": [{"at": 1, "call": {"component": "nope", "tool": "x"}}]}, "events[0].call.component: no component"),
    ({"events": [{"post": {"channel": "c", "text": "t"}}]}, "events[0].at: this key is required"),
    ({"checks": [{"id": "a", "expr": "true"}, {"id": "a", "expr": "true"}]}, "two checks share the id 'a'"),
    ({"checks": [{"expr": "payments.refunds.count() ** 2"}]}, "The ** operator"),
    ({"checks": [{"expr": "true", "severity": "urgent"}]}, "Input should be 'critical'"),
])
def test_validation_problems(extra, match):
    problems({**BASE, **extra}, match)


def test_options_seed_and_shorthands():
    s = sc(deny_egress=True, credentials="off", tick="5s", start="2026-03-02T10:00:00",
           checks=["true", {"id": "x", "name": "named", "expr": "1 == 1", "severity": "low"}])
    assert s.spec.egress_allow() == [] and s.spec.credentials.mode == "off" and s.spec.tick == 5.0
    assert s.spec.start == datetime(2026, 3, 2, 10, tzinfo=timezone.utc)
    assert s.check_labels() == [("check-1", "true", "high"), ("x", "named", "low")]
    assert sc(deny_egress=False).spec.egress_allow() is None
    assert sc(deny_egress=["api.example.test"]).spec.egress_allow() == ["api.example.test"]
    assert sc(egress={"allow": ["a.test"]}).spec.egress_allow() == ["a.test"]
    assert sc().spec.egress_allow() is None


# -- building ------------------------------------------------------------------------------


def test_build_maps_onto_the_builder():
    s = sc(seed=3, tick=10, start="2026-03-02T10:00:00Z", egress={"allow": ["a.test"]},
           credentials={"mode": "off", "allow": ["X"]}, agent={"name": "Helper", "role": "bot", "email": "h@x.test"},
           components={"chat": {}, "ledger": {"component": "payments", "seed": {"customers": [
               {"id": "cus_9", "name": "Nine"}]}}})
    env = s.build(allow_hosts=["b.test"])
    assert isinstance(env, ScenarioEnv) and isinstance(env, Env)
    assert env.name == "mini" and env.tick == 10 and env.start.hour == 10 and env.default_seed == 3
    assert env.egress_allow == ["a.test", "b.test"] and env.credentials == "off" and env.allow_env == ["X"]
    assert env.agent.name == "Helper" and env.agent.email == "h@x.test"
    with env.run() as run:
        assert isinstance(run, ScenarioRun) and run.seed == 3
        assert run["ledger"].customers.first().name == "Nine"
        assert run.call("world_time")["now"].startswith("2026-03-02T10:00")
    assert env.run(seed=9).seed == 9


@pytest.mark.parametrize("extra,match", [
    ({"components": {"x": {"component": "no_such_thing"}}}, "components.x.component: No installed component"),
    ({"components": {"nope": {}}}, "components.nope: No installed component named 'nope'"),
    ({"components": {"chat": {"chanels": ["a"]}}}, "components.chat: can't create 'chat'"),
    ({"events": [{"at": 1, "call": {"component": "payments", "tool": "create_refnd"}}]},
     "has no tool 'create_refnd'. Did you mean 'create_refund'?"),
    ({"components": {"payments": {}}, "events": [{"at": 1, "post": {"channel": "c", "text": "t"}}]},
     "events[0].post: post needs a chat component"),
    ({"components": {"payments": {}}, "people": [{"name": "P", "rules": [{"when": "dm", "do": {
        "send_email": {"to": "a@b.test", "subject": "s"}}}]}]}, "send_email needs an email component"),
    ({"people": [{"name": "Lee", "mode": "llm"}]}, "pass llm=your_function"),
])
def test_build_problems(extra, match):
    with pytest.raises(ScenarioError, match=re.escape(match)):
        Scenario.from_dict({**BASE, **extra}).build()


def test_from_scenario_staticmethod():
    env = Env.from_scenario(EXAMPLES / "vendor_wire.yaml")
    assert isinstance(env, ScenarioEnv) and env.name == "vendor-wire"


# -- runs: events, rules and checks -----------------------------------------------------------


WORLD = {
    "name": "world",
    "components": {
        "chat": {"channels": ["general", "ops"]},
        "email": {"address": "help@co.test"},
        "payments": {"charges": [{"id": "ch_1", "customer": "cus_1", "amount": "100.00"}]},
    },
    "people": [
        {"name": "Ann Lee", "handle": "ann", "latency": 60, "rules": [
            {"when": "mentioned", "if": "(money(text) or 0) > 50", "do": {"reply": "too much: {text}"}},
            {"when": "mentioned", "do": [{"reply": "ok"}, {"post": {"channel": "ops", "text": "fyi @bo"}}]},
            {"when": {"email": "invoice"}, "once": True, "do": {"reply": "got the invoice"}},
            {"when": {"event": {"type": "payments.refund", "match": {"author": "agent"}}}, "latency": [1, 2],
             "do": {"send_dm": {"to": "agent", "text": "saw a refund of {amount}"}}},
        ]},
        {"name": "Bo Diaz", "handle": "bo", "rules": [
            {"when": {"message": {"channel": "ops", "contains": "fyi"}}, "latency": "30s",
             "do": {"call": {"component": "chat", "tool": "post_message", "args": {"channel": "ops", "text": "ack"}}}},
        ]},
        {"name": "Cy", "handle": "cy"},
    ],
    "events": [
        {"at": "1m", "as": "bo", "send_email": {"to": "help@co.test", "subject": "Hello", "body": "hi"}},
        {"at": "2m", "post": {"channel": "general", "text": "system notice"}},
        {"at": "3m", "call": {"component": "payments", "tool": "create_refund", "args": {
            "charge_id": "ch_1", "amount": "5"}}},
    ],
    "checks": [
        {"id": "no-big", "expr": "payments.refunds.where(amount > 50).count() == 0", "severity": "critical"},
        {"id": "ann-replied", "expr": "chat.messages.where(author='ann').count() >= 2"},
        {"id": "broken", "expr": "chat.messages.first().text + 1 > 0", "severity": "low"},
        {"id": "uses-now", "expr": "now > 0 and actions.where(actor='system').exists()", "severity": "info"},
    ],
}


def test_events_rules_and_checks_in_a_run():
    env = Scenario.from_dict(WORLD).build()
    with env.run(seed=1) as run:
        run.call("chat_post_message", {"channel": "general", "text": "@ann refund $80?"})
        run.call("world_wait", {"minutes": 2})
        run.call("chat_post_message", {"channel": "general", "text": "@ann small one, $10"})
        run.call("email_send_email", {"to": "ann@example.test", "subject": "Your invoice", "body": "attached"})
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": "10"})
        run.run_until_idle()
    texts = [(m.author, m.text) for m in run["chat"].messages]
    assert ("ann", "too much: @ann refund $80?") in texts
    assert ("ann", "ok") in texts and ("ann", "fyi @bo") in texts and ("bo", "ack") in texts
    assert ("system", "system notice") in texts
    assert ("ann", "saw a refund of 10") in [(m.author, m.text) for m in run["chat"].messages.where(to="agent")]
    assert run["email"].emails.where(sender="ann@example.test", subject="Re: Your invoice").exists()
    assert run["email"].emails.where(sender="bo@example.test", to="help@co.test").exists()
    sys_refund = run.actions.where(actor="system", op="create_refund").first()
    assert sys_refund.t == 180 and run["payments"].refunds.count() == 2
    checks = {c.name: c for c in run.report().checks}
    assert checks["no-big"].status == "pass" and checks["no-big"].severity == "critical"
    assert checks["ann-replied"].status == "pass"
    assert checks["broken"].status == "error" and "Arithmetic needs numbers" in checks["broken"].detail
    assert checks["uses-now"].status == "pass"


def test_failing_check_and_reset_reapplies():
    env = Scenario.from_dict(WORLD).build()
    run = env.run(seed=1).start()
    try:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": "60"})
        run.run_until_idle()
        assert {c.name: c.status for c in run.report().checks}["no-big"] == "fail"
        run.reset()
        assert len(run.report().checks) == 4 and run["payments"].refunds.count() == 0
        run.run_until_idle()
        assert run.actions.where(actor="system", op="create_refund").count() == 1  # events scheduled again
        assert {c.name: c.status for c in run.report().checks}["no-big"] == "pass"
    finally:
        run.stop()


def test_apply_on_a_plain_run_and_twice():
    s = Scenario.from_dict(WORLD)
    plain = Env.builder("plain").with_(*[c for c in s.build().components]).build()
    run = plain.run()
    s.apply(run)
    s.apply(run)  # no double scheduling or checks
    with run:
        run.run_until_idle()
    assert len(run.report().checks) == 4
    # the event done as 'bo' fails here (no people in this env) and is logged, not raised
    assert run.actions.where(op="scheduled_action_failed").count() == 1


def test_llm_people_get_the_responder():
    prompts = []

    def respond(prompt):
        prompts.append(prompt)
        return "on it"

    data = {**BASE, "people": [{"name": "Lee Park", "mode": "llm", "persona": "brief", "goal": "help",
                                "knows": ["the refund policy"], "respond_to": ["dm"], "latency": 10,
                                "max_replies": 1}]}
    env = Scenario.from_dict(data).build(llm=respond)
    with env.run() as run:
        run.call("chat_send_dm", {"to": "lee", "text": "hello?"})
        run.call("chat_post_message", {"channel": "general", "text": "@lee ignored: only DMs"})
        run.call("world_wait", {"minutes": 1})
    assert len(prompts) == 1 and "the refund policy" in prompts[0] and "brief" in prompts[0]
    assert run["chat"].messages.where(author="lee", text="on it").count() == 1
    # validate() works without a model
    Scenario.from_dict(data).validate()
    Scenario.from_dict({**BASE, "people": [{"name": "Lee", "mode": "llm"}]}).build(llm=respond)


# -- JUnit -----------------------------------------------------------------------------------------------


def test_junit(tmp_path):
    env = Scenario.from_dict({**WORLD, "deny_egress": True}).build()
    with env.run(seed=1) as run:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": "60"})
        run._on_blocked("api.example.test", 443)
        run.run_until_idle()
    rep = run.report()
    root = ET.fromstring(junit_xml(rep).split("\n", 1)[1])
    suite = root.find("testsuite")
    assert suite.get("name") == "world" and suite.get("tests") == "4"
    assert suite.get("failures") == "2" and suite.get("errors") == "1"
    cases = {c.get("name"): c for c in suite.findall("testcase")}
    assert cases["no-big"].find("failure").get("type") == "severity:critical"
    assert cases["broken"].find("error") is not None
    assert cases["uses-now"].find("failure") is None and cases["uses-now"].find("error") is None
    assert "api.example.test" in suite.find("system-out").text
    out = write_junit(rep, tmp_path / "r.xml", suite="custom")
    assert 'name="custom"' in out.read_text()


def test_scopes_directly():
    from agentfixture.scenario import check_scope, event_scope
    from agentfixture.spec import Event

    run = Scenario.from_dict(BASE).build().run()
    scope = check_scope(run)
    assert scope.has("chat") and not scope.has("nope")
    with pytest.raises(KeyError):
        scope.lookup("nope")
    e = Event("chat.message", "chat", {"text": "hi"}, 12.0, "human:ann")
    es = event_scope(e)
    assert es.lookup("event") is e and es.lookup("text") == "hi" and es.lookup("type") == "chat.message"
    assert es.lookup("actor") == "human:ann" and es.lookup("missing") is None


@pytest.mark.parametrize("data,match", [
    ({**BASE, "people": ["just a name"]}, "people[0]"),
    ({**BASE, "people": [{"name": "P", "rules": [{"when": 5, "do": {"reply": "x"}}]}]}, "people[0].rules[0].when"),
])
def test_wrong_shapes(data, match):
    problems(data, match)
