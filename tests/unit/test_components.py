from decimal import Decimal

import pytest

from agentfixture import Env, Human
from agentfixture.components import Bank, Chat, Email, Payments, Slack, SQLDatabase, Teams
from agentfixture.registry import discover
from agentfixture.testkit import conformance

PEOPLE = [Human("Sam Doe", handle="sam")]


@pytest.mark.parametrize("component", [
    Chat(["general", "ops"]),
    Teams({"Support": ["general"]}),
    Slack(["general"]),
    Email(),
    Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "100.00"}],
             examples=[("create_refund", {"charge_id": "ch_1", "amount": "10"}), ("list_refunds", {})]),
    Bank(),
    SQLDatabase("CREATE TABLE t (x INTEGER)", "INSERT INTO t VALUES (1)", allow_writes=True,
                examples=[("query", {"sql": "SELECT * FROM t"}), ("execute", {"sql": "INSERT INTO t VALUES (2)"})]),
], ids=lambda c: c.name)
def test_conformance(component):
    assert conformance(component, people=PEOPLE).ok


def test_entry_points_registered():
    names = {i.name for i in discover()}
    assert {"chat", "teams", "slack", "email", "payments", "bank", "sql"} <= names


def test_payments_rules():
    p = Payments(charges=[{"id": "ch_1", "customer": "c", "amount": "100.00"}])
    with Env.builder("t").with_(p).build().run() as run:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": "60"})
        res = run.handle("payments_create_refund", {"charge_id": "ch_1", "amount": "50"})
        assert res.is_error and "amount_exceeds_charge" in res.content
        assert run["payments"].charges.first().amount_refunded == Decimal("60")
        assert run.handle("payments_get_charge", {"charge_id": "nope"}).is_error


def test_bank_limits():
    b = Bank(accounts=[{"id": "A", "name": "Ops", "balance": "1000"}], transfer_limit=500)
    with Env.builder("t").with_(b).build().run() as run:
        assert "over_limit" in run.handle("bank_transfer", {"from_account": "A", "to": "X", "amount": "600"}).content
        run.call("bank_transfer", {"from_account": "A", "to": "X", "amount": "400"})
        assert run["bank"].accounts.first().balance == Decimal("600")


def test_sql_read_only_by_default():
    db = SQLDatabase("CREATE TABLE t (x INTEGER)", "INSERT INTO t VALUES (1)")
    with Env.builder("t").with_(db).build().run() as run:
        assert run.call("db_query", {"sql": "SELECT x FROM t"})["rows"] == [[1]]
        assert "sql_error" in run.handle("db_query", {"sql": "DELETE FROM t"}).content
        assert "writes_disabled" in run.handle("db_execute", {"sql": "DELETE FROM t"}).content
        assert run.components["db"].sql("SELECT COUNT(*) FROM t") == [(1,)]
        assert run.call("db_describe_table", {"table": "t"})[0]["column"] == "x"


def test_teams_channel_ids():
    t = Teams({"Support": ["general", "#refunds"]})
    with Env.builder("t").with_(t).build().run() as run:
        assert [c["channel"] for c in run.call("teams_list_channels")] == ["Support/general", "Support/refunds"]
        run.call("teams_post_message", {"channel": "Support/refunds", "text": "hi"})
        assert run["teams"].messages.first().channel == "Support/refunds"
