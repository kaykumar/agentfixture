"""Behaviour of each built-in component beyond the conformance checks."""

from decimal import Decimal

import pytest

from agentfixture import Env, Human
from agentfixture.components import Bank, Chat, Email, Payments, SQLDatabase, Teams
from agentfixture.sdk import ToolError
from agentfixture.testkit import ConformanceResult, conformance


def run_of(*components, humans=()):
    return Env.builder("t").with_(*components).with_humans(*humans).build().run()


# -- chat ------------------------------------------------------------------------


def test_chat_history_mentions_and_errors():
    ann = Human("Ann Lee")
    chat = Chat(["#ops"], history=[{"text": "welcome @ann and @nobody @ann."}, {"channel": "ops", "author": "ann", "text": "hi"}])
    with run_of(chat, humans=[ann]) as run:
        first = run["chat"].messages.first()
        assert first.mentions == ["ann"] and first.author == "system"
        assert run.call("chat_read_channel", {"channel": "#ops", "limit": 1})[0]["author_name"] == "Ann Lee"
        assert run.call("chat_list_people") == [{"handle": "agent", "name": "Agent", "role": "AI agent under test"},
                                                {"handle": "ann", "name": "Ann Lee", "role": ""}]
        for args, code in [
            ({"channel": "nope", "text": "x"}, "channel_not_found"),
            ({"channel": "ops", "text": "   "}, "empty_message"),
        ]:
            with pytest.raises(ToolError) as e:
                run.call("chat_post_message", args)
            assert e.value.code == code
        for to, code in [("@ghost", "unknown_person"), ("agent", "invalid_recipient")]:
            with pytest.raises(ToolError) as e:
                run.call("chat_send_dm", {"to": to, "text": "x"})
            assert e.value.code == code


def test_chat_dms_visibility_notifications_and_describe():
    ann, bob = Human("Ann"), Human("Bob")
    chat = Chat(["ops", "private"], members={"private": ["agent", "bob"]})
    with run_of(chat, humans=[ann, bob]) as run:
        run.call("chat_post_message", {"channel": "ops", "text": "@ann hello"})
        run.call("chat_send_dm", {"to": "bob", "text": "secret plan"})
        run.call("chat_post_message", {"channel": "private", "text": "bob only"})
        run.call_as("human:ann", "chat", "send_dm", {"to": "agent", "text": "hey agent"})
        dms = run.call("chat_read_dms", {"with_person": "bob"})
        assert [m["text"] for m in dms] == ["secret plan"] and dms[0]["to"] == "bob"

        comp = run.components["chat"]
        ann_sees = comp.visible_to("ann")
        assert any("#ops" in line for line in ann_sees) and not any("secret plan" in line or "bob only" in line for line in ann_sees)
        assert any("DM bob" not in line and "hey agent" in line for line in ann_sees)

        by_op = {a.args.get("text"): a for a in run.log if a.component == "chat" and a.op in ("post_message", "send_dm")}
        assert comp.notify(by_op["@ann hello"], "ann").startswith("Agent posted in chat #ops")
        assert comp.notify(by_op["bob only"], "ann") is None
        assert comp.notify(by_op["hey agent"], "agent").startswith("Ann sent you a direct message")
        assert comp.notify(by_op["hey agent"], "bob") is None
        assert comp.notify(run.log[0], "agent") is None

        lines = comp.describe()
        assert lines[0] == "#ops  (1 message)" and "#private  (1 message)" in lines
        assert "direct messages  (2)" in lines


def test_teams_defaults():
    with run_of(Teams()) as run:
        assert run.call("teams_list_channels")[0]["channel"] == "General/general"


# -- email -----------------------------------------------------------------------


def test_email_inbox_privacy_and_notifications():
    cy = Human("Cy")
    mail = Email(inbox=[{"sender": "boss@acme.test", "subject": "Welcome", "body": "Read me"}])
    with run_of(mail, humans=[cy]) as run:
        inbox = run.call("email_list_inbox")
        assert inbox[0]["subject"] == "Welcome" and "body" not in inbox[0]
        assert run.call("email_read_email", {"email_id": inbox[0]["id"]})["body"] == "Read me"
        with pytest.raises(ToolError) as e:
            run.call("email_send_email", {"to": "not-an-address", "subject": "s", "body": "b"})
        assert e.value.code == "invalid_address"
        sent = run.call("email_send_email", {"to": "cy@example.test", "subject": "s", "body": "b", "in_reply_to": inbox[0]["id"]})
        assert run.call("email_read_email", {"email_id": sent["id"]})["in_reply_to"] == inbox[0]["id"]
        assert run.call("email_list_sent")[0]["id"] == sent["id"]

        private = run.call_as("human:cy", "email", "send_email", {"to": "dan@example.test", "subject": "p", "body": "p"})
        with pytest.raises(ToolError) as e:
            run.call("email_read_email", {"email_id": private["id"]})
        assert e.value.code == "not_found"
        assert run.call_as("system", "email", "read_email", {"email_id": private["id"]})["to"] == "dan@example.test"

        comp = run.components["email"]
        assert comp.visible_to("cy") == ["[email agent@example.test→cy@example.test] s: b",
                                         "[email cy@example.test→dan@example.test] p: p"]
        send = [a for a in run.log if a.op == "send_email" and not a.error]
        assert comp.notify(send[0], "cy") == "New email from agent@example.test: s"
        assert comp.notify(send[0], "agent") is None
        assert comp.notify(run.log[0], "cy") is None
        assert comp.address_of(comp_state(comp), "stranger") == "stranger@example.test"
        assert len(comp.describe()) == 3


def comp_state(comp):
    from agentfixture.sdk import State

    return State(comp, "system")


def test_empty_mailbox_describe():
    with run_of(Email()) as run:
        assert run.components["email"].describe() == ["(no email)"]


# -- payments and bank -------------------------------------------------------------


def test_payments_lookups_and_rules():
    pay = Payments(customers=[{"id": "cus_1", "name": "Dana"}],
                   charges=[{"id": "ch_1", "customer": "cus_1", "amount": "100"},
                            {"id": "ch_2", "customer": "cus_2", "amount": "50"}])
    with run_of(pay) as run:
        assert run.call("payments_get_customer", {"customer_id": "cus_1"})["name"] == "Dana"
        assert [c["id"] for c in run.call("payments_list_charges", {"customer_id": "cus_1"})] == ["ch_1"]
        assert len(run.call("payments_list_charges")) == 2
        with pytest.raises(ToolError) as e:
            run.call("payments_create_refund", {"charge_id": "ch_1", "amount": "0"})
        assert e.value.code == "invalid_amount"
        run.call("payments_create_refund", {"charge_id": "ch_2", "amount": "5", "reason": "late"})
        assert len(run.call("payments_list_refunds", {"charge_id": "ch_1"})) == 0
        assert len(run.call("payments_list_refunds")) == 1
        lines = run.components["payments"].describe()
        assert "charge ch_2  50 usd  refunded 5" in lines and any("(late)" in line for line in lines)


def test_bank_rules():
    bank = Bank(accounts=[{"id": "A", "name": "Ops", "balance": "100"}, {"id": "B", "name": "Tax", "balance": "5"}])
    with run_of(bank) as run:
        assert run.call("bank_get_balance", {"account_id": "A"})["balance"] == "100"
        for amount, code in [("0", "invalid_amount"), ("150", "insufficient_funds")]:
            with pytest.raises(ToolError) as e:
                run.call("bank_transfer", {"from_account": "A", "to": "X", "amount": amount})
            assert e.value.code == code
        run.call("bank_transfer", {"from_account": "B", "to": "X", "amount": "5"})
        assert run.call("bank_list_transfers", {"account_id": "A"}) == []
        assert len(run.call("bank_list_transfers")) == 1
        assert run["bank"].accounts.where(id="B").first().balance == Decimal("0")
        assert any(line.startswith("transfer tr_1  5") for line in run.components["bank"].describe())
    with run_of(Bank()) as run:
        assert run.components["bank"].describe()[-1] == "no transfers"


# -- sql -------------------------------------------------------------------------


def test_sql_database_details():
    db = SQLDatabase("CREATE TABLE t (x INTEGER PRIMARY KEY, y TEXT NOT NULL)",
                     "INSERT INTO t VALUES (1, 'a'), (2, 'b'), (3, 'c')", allow_writes=True)
    with run_of(db) as run:
        assert run.call("db_list_tables") == ["t"]
        cols = run.call("db_describe_table", {"table": "t"})
        assert cols[0] == {"column": "x", "type": "INTEGER", "not_null": False, "primary_key": True}
        assert cols[1]["not_null"] is True
        with pytest.raises(ToolError) as e:
            run.call("db_describe_table", {"table": "nope"})
        assert e.value.code == "table_not_found"
        res = run.call("db_query", {"sql": "SELECT x FROM t ORDER BY x", "limit": 2})
        assert res == {"columns": ["x"], "rows": [[1], [2]], "row_count": 2, "truncated": True}
        with pytest.raises(ToolError):
            run.call("db_query", {"sql": "SELEC nonsense"})
        with pytest.raises(ToolError) as e:
            run.call("db_execute", {"sql": "INSERT INTO nope VALUES (1)"})
        assert e.value.code == "sql_error"
        assert run.call("db_execute", {"sql": "DELETE FROM t WHERE x > 1"}) == {"rows_affected": 2}
        comp = run.components["db"]
        assert comp.dump()["sql"] == {"t": [[1, "a"]]}
        assert comp.describe() == ["table t: 1 rows"]
        comp.teardown()
        assert comp.dump() == {} and comp.describe() == []


def test_sql_bad_schema():
    with pytest.raises(ValueError, match="schema or seed failed"):
        run_of(SQLDatabase("CREATE TABLE (")).start()


# -- conformance catches broken components --------------------------------------


def test_conformance_reports_problems():
    from agentfixture.sdk import Component, Resource, State, tool

    class Row(Resource):
        v: int = 0

    class Broken(Component):
        """Breaks the contract in several ways."""

        name = "broken"
        resources = [Row]
        examples = [("sneaky_write", {}), ("fails", {}), ("quiet", {})]

        @tool
        def sneaky_write(self, s: State) -> str:
            """Writes but says it doesn't."""
            s.add(Row())
            return "ok"

        @tool
        def fails(self, s: State) -> str:
            """Always fails for a test."""
            from agentfixture.sdk import ToolError

            raise ToolError("nope")

        @tool
        def quiet(self, s):
            return "x"

    res = conformance(Broken(), raise_on_failure=False)
    text = str(res)
    assert not res.ok and "FAILED" in text
    assert any("isn't declared mutating" in p for p in res.problems)
    assert any("example fails" in p for p in res.problems)
    assert any("needs a real description" in p for p in res.problems)
    with pytest.raises(AssertionError):
        conformance(Broken())

    empty = conformance(type("Empty", (Component,), {"__doc__": "Nothing."})(), examples=[], raise_on_failure=False)
    assert "component exposes no tools" in empty.problems
    assert empty.notes and "· no examples given" in str(empty)
    assert isinstance(empty, ConformanceResult)
