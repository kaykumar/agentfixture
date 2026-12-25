"""The Postgres, Mailpit and Backlot adapters in real Docker containers. Skipped when Docker isn't running.

Backlot publishes no image, so its test runs only when AGENTFIXTURE_BACKLOT_IMAGE names one built from
Backlot's Dockerfile (``docker build -t backlot https://github.com/brekkylab/backlot.git``).
"""

import os
import smtplib
import subprocess

import pytest

from agentfixture import Env
from agentfixture.adapters import Backlot, Mailpit, Postgres, docker_available
from agentfixture.testkit import conformance

pytestmark = pytest.mark.skipif(not docker_available(), reason="needs a running Docker daemon")


def no_containers_left():
    r = subprocess.run(["docker", "ps", "-q", "--filter", "label=agentfixture=1"], capture_output=True, text=True)
    return r.stdout.strip() == ""


def test_postgres_container():
    psycopg = pytest.importorskip("psycopg")
    pg = Postgres("CREATE TABLE orders (id serial PRIMARY KEY, total numeric, status text);",
                  "INSERT INTO orders (total, status) VALUES (120.50, 'open'), (80, 'shipped');", allow_writes=True,
                  examples=[("list_tables", {}), ("query", {"sql": "SELECT * FROM orders"}),
                            ("execute", {"sql": "UPDATE orders SET status = 'refunded' WHERE id = 1"})])
    assert conformance(pg).ok
    with Env.builder("t").with_(pg).deny_egress().build().run() as run:
        assert run.call("sql_query", {"sql": "SELECT total FROM orders ORDER BY id"})["rows"] == [[120.5], [80]]
        with psycopg.connect(run.environ()["DATABASE_URL"], autocommit=True) as agent:
            agent.execute("DELETE FROM orders WHERE total > %s", (0,))
        # the recording proxy logged the agent's own SQL; the tool call above isn't a direct call
        deletes = run.direct.where(operation="DELETE")
        assert deletes.count() == 1 and deletes.first()["sql"] == "DELETE FROM orders WHERE total > $1"
        assert deletes.first()["commands"] == ["DELETE 2"] and deletes.first()["mutating"]
        assert run.actions.where(kind="direct").first().op.startswith("postgres.")
        assert not run.direct.where(lambda r: "SELECT total" in r["sql"]).exists()
        snap = run.components["sql"].snapshot()
        run.call("sql_execute", {"sql": "INSERT INTO orders (total, status) VALUES (1, 'new')"})
        run.components["sql"].restore(snap)
        assert run.call("sql_query", {"sql": "SELECT count(*) FROM orders"})["rows"] == [[0]]
        run.reset()
        assert run.call("sql_query", {"sql": "SELECT count(*) FROM orders"})["rows"] == [[2]]
        assert not run.blocked
    assert no_containers_left()


def test_mailpit_container():
    mp = Mailpit(inbox=[{"sender": "bob@example.test", "subject": "Refund?", "body": "Order 7 please"}])
    assert conformance(mp).ok
    with Env.builder("t").with_(mp).deny_egress().build().run() as run:
        inbox = run.call("email_list_inbox")
        assert run.call("email_read_email", {"email_id": inbox[0]["id"]})["body"] == "Order 7 please"
        sent = run.call("email_send_email", {"to": "bob@example.test", "subject": "Re: Refund?", "body": "Done",
                                             "in_reply_to": inbox[0]["id"]})
        assert run.call("email_read_email", {"email_id": sent["id"]})["in_reply_to"] == inbox[0]["id"]
        env = run.environ()
        with smtplib.SMTP(env["SMTP_HOST"], int(env["SMTP_PORT"])) as smtp:
            smtp.sendmail("tool@example.test", ["agent@example.test"], "Subject: direct\r\n\r\nhi\r\n")
        assert len(run.call("email_list_inbox")) == 2
        sent = run.direct.where(service="smtp", operation="send").first()
        assert sent["sender"] == "tool@example.test" and sent["to"] == ["agent@example.test"]
        assert sent["subject"] == "direct" and sent["status"] == 250
        assert run.direct.count() == 1  # the adapter's own seeding and tool calls aren't direct calls
        run.reset()
        assert [m["subject"] for m in run.call("email_list_inbox")] == ["Refund?"]
        assert not run.blocked
    assert no_containers_left()


@pytest.mark.skipif(not os.environ.get("AGENTFIXTURE_BACKLOT_IMAGE"), reason="set AGENTFIXTURE_BACKLOT_IMAGE")
def test_backlot_container(monkeypatch):
    import agentfixture.adapters.backlot as backlot_module

    monkeypatch.setattr(backlot_module.shutil, "which", lambda name: None)  # use the image, not a local install
    image = os.environ["AGENTFIXTURE_BACKLOT_IMAGE"]
    corpus = [{"source_type": "slack", "channel": "incidents", "author_email": "ava@acme.test",
               "created": "2026-02-10T18:00:00Z", "content": "Anyone seeing 502s?"}]
    assert conformance(Backlot(corpus, image=image)).ok
    with Env.builder("t").with_(Backlot(corpus, image=image)).build().run() as run:
        channels = run.call("backlot_call_api", {"service": "slack", "path": "conversations.list", "method": "POST",
                                                 "form": {}})["body"]["channels"]
        res = run.call("backlot_call_api", {"service": "slack", "path": "chat.postMessage", "method": "POST",
                                            "form": {"channel": channels[0]["id"], "text": "Looking"}})
        assert res["body"]["ok"] is True and run.log[-1].mutating
        run.reset()
        assert run.call("backlot_changes") == {}
    assert no_containers_left()
