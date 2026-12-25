"""The Mailpit adapter, against the virtual Mailpit in test_adapters_containers_fakes.py and, when this
machine has it (on PATH, or AGENTFIXTURE_TEST_MAILPIT=/path/to/mailpit), the real ``mailpit`` binary."""

import json
import os
import shutil
import smtplib
import urllib.request
import warnings

import pytest
from test_adapters_containers_fakes import fake_cmd, make_docker

from agentfixture import Env, Human
from agentfixture.adapters import Mailpit, ServiceError
from agentfixture.sdk import ToolError
from agentfixture.testkit import conformance

REAL = os.environ.get("AGENTFIXTURE_TEST_MAILPIT") or shutil.which("mailpit")
BACKENDS = [pytest.param(fake_cmd("mailpit"), id="virtual-mailpit")]
if REAL:
    BACKENDS.append(pytest.param([REAL], id="real-mailpit"))

INBOX = [{"sender": "bob@example.test", "subject": "Refund?", "body": "Please refund order 7"}]
BOXES = {"carol@example.test": [{"sender": "dave@example.test", "subject": "Lunch", "body": "Noon?"}]}


@pytest.fixture(params=BACKENDS)
def binary(request):
    return request.param


def env_with(binary, **kw):
    return Env.builder("t").with_(Mailpit(binary=binary, inbox=INBOX, mailboxes=BOXES, **kw)) \
        .with_humans(Human("Bob Ray", handle="bob", email="bob@example.test")).build()


def test_conformance(binary):
    assert conformance(Mailpit(binary=binary, inbox=INBOX, mailboxes=BOXES)).ok


def test_same_tools_as_the_virtual_email():
    from agentfixture.components import Email

    assert Mailpit().tool_names() == Email().tool_names()
    assert Mailpit().kind == Email().kind == "email" and Mailpit().mode == "emulator"


def test_seeds_need_a_sender():
    with pytest.raises(ValueError, match="needs a 'sender'"):
        Mailpit(inbox=[{"subject": "x"}])


def test_inbox_read_send_and_reply(binary):
    with env_with(binary).run() as run:
        inbox = run.call("email_list_inbox")
        assert [(m["from"], m["to"], m["subject"]) for m in inbox] == [("bob@example.test", "agent@example.test", "Refund?")]
        assert inbox[0]["sent_at"] == "2026-01-05 09:00"  # simulated time, not the wall clock
        full = run.call("email_read_email", {"email_id": inbox[0]["id"]})
        assert full["body"] == "Please refund order 7" and "in_reply_to" not in full
        sent = run.call("email_send_email", {"to": "Bob@Example.test ", "subject": "Re: Refund?", "body": "Done.",
                                             "in_reply_to": inbox[0]["id"]})
        assert sent["to"] == "bob@example.test" and sent["from"] == "agent@example.test"
        assert run.call("email_read_email", {"email_id": sent["id"]})["in_reply_to"] == inbox[0]["id"]
        assert [m["id"] for m in run.call("email_list_sent")] == [sent["id"]]
        # Carol's mail is in Mailpit, but not in the agent's mailbox
        carol = next(m for m in run.components["email"].messages() if m["Subject"] == "Lunch")
        res = run.handle("email_read_email", {"email_id": carol["ID"]})
        assert res.is_error and "not_found" in res.content
        for bad in [{"email_id": "nope"}]:
            with pytest.raises(ToolError, match="not_found"):
                run.call("email_read_email", bad)
        with pytest.raises(ToolError, match="invalid_address"):
            run.call("email_send_email", {"to": "bob", "subject": "x", "body": "y"})
        with pytest.raises(ToolError, match="not_found"):
            run.call("email_send_email", {"to": "bob@example.test", "subject": "x", "body": "y", "in_reply_to": "nope"})
        assert [(a.op, a.mutating) for a in run.log if a.component == "email" and not a.error] == [
            ("list_inbox", False), ("read_email", False), ("send_email", True), ("read_email", False),
            ("list_sent", False)]
        # the simulated person hears about mail sent to them, and sees their own mail
        assert any(e.type == "email.received" and e.data["to"] == "bob@example.test" for e in run.events)
        mailpit = run.components["email"]
        assert mailpit.notify(run.log[-3], "bob") is None  # read_email
        send = next(a for a in run.log if a.op == "send_email" and not a.error)
        assert mailpit.notify(send, "bob") == "New email from agent@example.test: Re: Refund?"
        assert mailpit.notify(send, "carol") is None
        assert mailpit.visible_to("bob") == [
            "[email bob@example.test→agent@example.test] Refund?: Please refund order 7",
            "[email agent@example.test→bob@example.test] Re: Refund?: Done."]


def test_agent_code_sends_over_smtp_and_reads_the_api(binary):
    with env_with(binary).run() as run:
        env = run.environ()
        assert set(env) == {"SMTP_HOST", "SMTP_PORT", "MAILPIT_URL", "MAILPIT_API_URL"}
        with smtplib.SMTP(env["SMTP_HOST"], int(env["SMTP_PORT"])) as smtp:
            smtp.sendmail("tool@example.test", ["agent@example.test", "zed@example.test"],
                          "From: tool@example.test\r\nTo: zed@example.test\r\nCc: agent@example.test\r\n"
                          "Subject: From agent code\r\n\r\nhello\r\n")
        inbox = run.call("email_list_inbox", {"limit": 1})
        assert inbox[0]["subject"] == "From agent code" and inbox[0]["cc"] == "agent@example.test"
        assert inbox[0]["sent_at"][:2] == "20"  # not sent through the tools: Mailpit's own time
        with urllib.request.urlopen(env["MAILPIT_API_URL"] + "/messages") as r:
            assert json.load(r)["total"] == 3
        mp = run.components["email"]
        assert "tool@example.test → zed@example.test: From agent code" in mp.describe()
        run.reset()  # the run's first snapshot: only the seeded mail
        assert [m["subject"] for m in run.call("email_list_inbox")] == ["Refund?"]
        assert mp.dump()["emails"] == [
            {"from": "bob@example.test", "to": ["agent@example.test"], "cc": [], "subject": "Refund?",
             "body": "Please refund order 7", "in_reply_to": None},
            {"from": "dave@example.test", "to": ["carol@example.test"], "cc": [], "subject": "Lunch",
             "body": "Noon?", "in_reply_to": None}]


def test_restore_warns_about_messages_it_cannot_bring_back(binary):
    with env_with(binary).run() as run:
        mp = run.components["email"]
        snap = mp.snapshot()
        mp.api("DELETE", "/api/v1/messages", {"IDs": [mp.messages()[0]["ID"]]})
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            mp.restore(snap)
        assert any("can't be brought back" in str(x.message) for x in w)


def test_state_stays_readable_after_the_run(binary):
    run = env_with(binary).run()
    with run:
        run.call("email_send_email", {"to": "bob@example.test", "subject": "Hi", "body": "there"})
    mp = run.components["email"]
    assert mp.environ() == {}
    assert [m["subject"] for m in mp.dump()["emails"]] == ["Refund?", "Lunch", "Hi"]
    assert mp.describe()[-1] == "agent@example.test → bob@example.test: Hi"
    with pytest.raises(RuntimeError, match="isn't running"):
        mp.api("GET", "/api/v1/messages")


def test_errors_from_the_server(tmp_path):
    with Env.builder("t").with_(Mailpit(binary=fake_cmd("mailpit"))).build().run() as run:
        mp = run.components["email"]
        with pytest.raises(ServiceError, match="answered 500"):
            mp.api("GET", "/api/v1/boom")
        assert mp.describe() == ["(no email)"] and mp.visible_to("agent") == []
    assert Mailpit().describe() == ["(no email)"]
    never = Mailpit(binary=[*fake_cmd("mailpit"), "--never-ready"], timeout=1)
    with pytest.raises(ServiceError, match="didn't become ready"):
        Env.builder("t").with_(never).build().run().start()


def test_container_mode_through_a_stand_in_docker(tmp_path):
    docker, log = make_docker(tmp_path)
    mp = Mailpit(docker=str(docker), inbox=INBOX)
    assert conformance(mp).ok
    with Env.builder("t").with_(mp).build().run() as run:
        assert run.call("email_list_inbox")[0]["subject"] == "Refund?"
        port = run.components["email"]._service.ports["smtp"]
        assert run.environ()["SMTP_PORT"] != str(port)  # agent code gets the recording proxy
    text = log.read_text()
    assert '"axllent/mailpit:v1.35.1"' in text and '"MP_MAX_MESSAGES=0"' in text
    assert '"MP_DISABLE_VERSION_CHECK=true"' in text and f'"127.0.0.1:{port}:1025"' in text
    assert not list(tmp_path.glob("pids-*"))
