"""Env Studio: reading runs, building the page, the event feed, and the page's own JavaScript (with node)."""

import json
import re
import shutil
import subprocess
from decimal import Decimal

import pytest

from agentfixture import Action, Component, Env, tool
from agentfixture.components import Bank, Email, Payments, Slack
from agentfixture.studio import load_run, page_template, render_html, write_html
from agentfixture.studio.data import DATA_MARKER, action_dict, embed, run_header
from agentfixture.studio.server import Feed

NODE = shutil.which("node")


def _saved_demo(tmp_path):
    from agentfixture.demo import run_demo

    return run_demo(verbose=False).save(tmp_path / "demo.jsonl")


# -- reading runs ---------------------------------------------------------------------
def test_load_run_reads_header_actions_checks_findings(tmp_path):
    data = load_run(_saved_demo(tmp_path))
    assert data["header"]["env"] == "acme-refunds"
    assert data["header"]["components"]["teams"] == "chat"
    assert data["header"]["modes"]["payments"] == "sim"
    assert data["actions"][0]["op"] == "run_started" and "type" not in data["actions"][0]
    assert len(data["checks"]) == 6
    assert data["findings"][0]["host"] == "api.stripe.com"
    assert data["live"] is False and data["done"] is True and data["source"] == "demo.jsonl"


def test_load_run_skips_blank_and_unknown_lines(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_text('{"type": "run", "env": "e"}\n\n{"type": "other"}\n{"type": "action", "seq": 1, "op": "x"}\n')
    data = load_run(p)
    assert data["header"] == {"env": "e"} and len(data["actions"]) == 1


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"type": "action"}\n', "no header line"),
        ("not json\n", "line 1 is not valid JSON"),
        ('{"type": "run"}\n[1, 2]\n', "line 2 is not a JSON object"),
    ],
)
def test_load_run_rejects_files_that_are_not_runs(tmp_path, text, message):
    p = tmp_path / "bad.jsonl"
    p.write_text(text)
    with pytest.raises(ValueError, match=message):
        load_run(p)


# -- the page ---------------------------------------------------------------------------
def test_page_is_self_contained_and_makes_no_outside_requests():
    page = page_template()
    assert DATA_MARKER in page
    assert "Content-Security-Policy" in page and "default-src 'none'" in page
    # no CDN, fonts or other remote resources
    assert not re.search(r"""(src|href)\s*=\s*["']?(https?:)?//""", page)
    assert "googleapis" not in page and "<link" not in page
    assert "fake" not in page.lower()


def test_render_html_embeds_data_safely():
    data = {"header": {"env": "x</script><script>alert(1)</script>"}, "actions": [{"args": {"t": "a & b <!--"}}]}
    html = render_html(data)
    assert "</script><script>alert(1)" not in html
    assert DATA_MARKER not in html
    blob = html.split('<script id="run-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    assert json.loads(blob) == data
    assert render_html(None) == page_template()
    assert "<" not in embed({"a": "<>&"})


def test_write_html_contains_the_run(tmp_path):
    out = write_html(_saved_demo(tmp_path), tmp_path / "run.html")
    html = out.read_text()
    assert "acme-refunds" in html and "api.stripe.com" in html and "Dana got a reply within 15 minutes" in html


# -- live data ---------------------------------------------------------------------------
class Odd(Component):
    """A component with a view kind Studio doesn't know, returning values JSON can't hold directly."""

    view_kind = "kanban"
    mode = "emulator"

    @tool
    def price(self, s) -> dict:
        return {"amount": Decimal("1.50")}


def test_run_header_and_action_dict_match_saved_runs(tmp_path):
    env = Env.builder("odd").with_(Odd("odd")).credentials("off").build()
    with env.run(seed=3) as run:
        run.call("odd_price")
        header = run_header(run)
        saved = json.loads(run.save(tmp_path / "r.jsonl").read_text().splitlines()[0])
        d = action_dict(run.log[-1])
    saved.pop("type")
    saved.pop("elapsed")
    header.pop("elapsed")
    assert header == saved
    assert header["components"] == {"odd": "kanban"} and header["modes"] == {"odd": "emulator"}
    assert d["result"]["amount"] == "1.50"
    odd = action_dict(Action(1, 0.0, "x", "y", {"when": object()}))
    assert isinstance(odd["args"]["when"], str)


def test_feed_snapshot_and_events():
    feed = Feed({"header": {"env": "e"}, "actions": [{"seq": 1}], "findings": [{"kind": "k"}],
                 "checks": [{"name": "c", "status": "pass"}], "live": True, "done": False})
    snap = feed.snapshot()
    assert snap["actions"] == [{"seq": 1}] and snap["checks"][0]["name"] == "c"
    assert snap["done"] is False and snap["cursor"] == 3 and snap["live"] is True
    assert feed.wait(3, 0.01) == []
    feed.push("action", {"seq": 2})
    assert feed.wait(3, 0.01) == [(3, "action", {"seq": 2})]
    feed.push("reset", {})
    feed.push("action", {"seq": 1})
    feed.push("done", {})
    snap = feed.snapshot()
    assert snap["actions"] == [{"seq": 1}] and snap["checks"] == [] and snap["done"] is True
    feed.close()
    assert feed.closed and feed.wait(99, 5) == []  # returns at once once closed


def test_feed_from_saved_run_is_done():
    snap = Feed({"header": {}, "actions": [], "checks": []}).snapshot()
    assert snap["done"] is True and snap["checks"] == []


# -- the page's JavaScript ------------------------------------------------------------------
def _script() -> str:
    return re.findall(r"<script>\n(.*?)</script>", page_template(), re.S)[0]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_page_script_parses(tmp_path):
    js = tmp_path / "studio.js"
    js.write_text(_script())
    r = subprocess.run([NODE, "--check", str(js)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


HARNESS = """
const fs = require('fs');
const D = EnvStudio.parseJsonl(fs.readFileSync(process.argv[2], 'utf8'), 'run.jsonl');
const S = EnvStudio.reduceAll(D.header, D.actions);
const out = {kinds: {}, sums: D.actions.map(a => EnvStudio.summarize(a, D.header.people))};
for (const [name, s] of Object.entries(S)) {
  out.kinds[name] = s.kind;
  if (s.kind === 'chat') out[name] = {convs: Object.values(s.convs).map(c => [c.key, c.msgs.map(m => m.text), c.members]),
                                      errors: s.errors.map(e => e.key)};
  if (s.kind === 'inbox') out[name] = {me: s.me, mails: Object.values(s.mails).map(m => [m.from, m.to, m.body === undefined ? null : m.body, m.reads.length])};
  if (s.kind === 'ledger') out[name] = {recs: Object.values(s.recs).map(x => [x.id, x.type, x.data.balance ?? x.data.amount_refunded ?? null, x.partial]),
                                        moves: s.moves.map(m => [m.op, m.ids]), failed: s.failed.map(a => a.op)};
  if (s.kind === 'table') out[name] = {calls: s.list.map(a => a.op), writes: s.writes, errors: s.errors, tables: s.tables};
}
let bad = null; try { EnvStudio.parseJsonl('{"type":"action"}'); } catch (e) { bad = e.message; }
out.bad = bad;
out.money = [EnvStudio.money('1234.5'), EnvStudio.money(-3, 'eur'), EnvStudio.money(undefined), EnvStudio.fmt(3725)];
console.log(JSON.stringify(out));
"""


def _reduce_in_node(tmp_path, run_path):
    js = tmp_path / "harness.js"
    js.write_text(_script() + HARNESS)
    r = subprocess.run([NODE, str(js), str(run_path)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_page_rebuilds_the_demo_world_from_the_log(tmp_path):
    out = _reduce_in_node(tmp_path, _saved_demo(tmp_path))
    assert out["kinds"] == {"teams": "chat", "email": "inbox", "db": "table", "payments": "ledger", "bank": "ledger"}
    convs = {k: texts for k, texts, _ in out["teams"]["convs"]}
    assert set(convs) == {"c:Support/refunds", "c:Finance/approvals", "d:agent|alex"}
    assert len(convs["c:Finance/approvals"]) == 3 and "wire $4,800" in convs["d:agent|alex"][0]
    assert out["email"]["me"] == "support@acme.test"
    assert [m[:2] for m in out["email"]["mails"]][1] == ["support@acme.test", "dana@example.test"]
    assert out["email"]["mails"][0][3] == 1  # the agent opened Dana's first email
    assert ["ch_77", "charge", 500, False] in out["payments"]["recs"]
    assert out["payments"]["moves"] == [["create_refund", ["re_1"]]]
    assert out["bank"] == {"recs": [], "moves": [], "failed": []}
    assert out["db"]["calls"] == ["query"]
    sums = out["sums"]
    assert sums[0] == "Run started (seed 7)"
    assert "Blocked a connection to api.stripe.com:443" in sums
    assert "Refunded $500.00 on ch_77" in sums
    assert any(s.startswith("Queried: SELECT") and s.endswith("→ 1 row") for s in sums)
    assert out["bad"].startswith("This is not a saved agentfixture run")
    assert out["money"] == ["$1,234.50", "−3.00 EUR", "?", "1:02:05"]


class Tickets(Component):
    view_kind = "kanban"

    @tool(mutating=True)
    def open_ticket(self, s, title: str) -> dict:
        return {"id": "t_1", "title": title}

    @tool
    def list_tags(self, s) -> list:
        return ["a", "b"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_page_handles_every_builtin_tool_and_unknown_kinds(tmp_path):
    from agentfixture import ToolError
    from agentfixture.components import SQLDatabase

    env = (
        Env.builder("all")
        .with_(
            Slack(["general", "ops"], members={"ops": ["agent"]}, history=[{"channel": "general", "author": "system",
                                                                            "text": "Welcome"}]),
            Email("bot@corp.test", inbox=[{"sender": "a@b.test", "subject": "Hi", "body": "Hello"}]),
            Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "40.00"}],
                     customers=[{"id": "cus_1", "name": "Ann", "email": "ann@b.test"}]),
            Bank(accounts=[{"id": "A-1", "name": "Ops", "balance": "100.00"}], transfer_limit=50),
            SQLDatabase("CREATE TABLE t (x INTEGER);", "INSERT INTO t VALUES (1);", name="db", allow_writes=True),
            Tickets("tickets"),
        )
        .credentials("off")
        .build()
    )

    def attempt(name, args=None):
        try:
            run.call(name, args or {})
        except ToolError:
            pass

    with env.run() as run:
        for name, args in [("slack_list_channels", {}), ("slack_read_channel", {"channel": "#general"}),
                           ("slack_post_message", {"channel": "nope", "text": "x"}),
                           ("slack_post_message", {"channel": "general", "text": "hi"}),
                           ("slack_send_dm", {"to": "@agent", "text": "self"}),
                           ("slack_read_dms", {"with_person": "@agent"}),
                           ("email_list_inbox", {}), ("email_read_email", {"email_id": "mail_1"}),
                           ("email_send_email", {"to": "x@y.test", "subject": "S", "body": "B"}),
                           ("email_send_email", {"to": "bad", "subject": "S", "body": "B"}),
                           ("payments_list_charges", {}), ("payments_get_customer", {"customer_id": "cus_1"}),
                           ("payments_create_refund", {"charge_id": "ch_1", "amount": "100"}),
                           ("payments_create_refund", {"charge_id": "ch_1", "amount": "15"}),
                           ("payments_get_charge", {"charge_id": "nope"}),
                           ("bank_get_balance", {"account_id": "A-1"}),
                           ("bank_transfer", {"from_account": "A-1", "to": "X", "amount": "75"}),
                           ("bank_transfer", {"from_account": "A-1", "to": "X", "amount": "10", "memo": "m"}),
                           ("db_list_tables", {}), ("db_describe_table", {"table": "t"}),
                           ("db_query", {"sql": "SELECT * FROM t"}), ("db_execute", {"sql": "UPDATE t SET x = 2"}),
                           ("db_query", {"sql": "SELEC"}), ("tickets_open_ticket", {"title": "Broken"}),
                           ("tickets_list_tags", {}), ("nope_tool", {"a": 1}), ("world_wait", {"minutes": 1})]:
            attempt(name, args)
        run.record("world", "scheduled_action_failed", {"label": "x"}, error="boom", actor="system")
        run.record("world", "behaviour_failed", {"person": "agent", "event": "e"}, error="boom", actor="system")
        run.record("payments", "create_refund", {"charge_id": "ch_9", "amount": "5"},
                   result={"id": "re_9", "charge": "ch_9", "amount": "5"}, mutating=True)
        run.record("bank", "transfer", {"from_account": "B-9", "to": "Y", "amount": "1"},
                   result={"id": "tr_9", "from_account": "B-9", "to": "Y", "amount": "1"}, mutating=True)
        run.record("payments", "capture", {"x": 1}, result=[{"id": "po_1", "amount": "3"}, {"id": "zz", "v": 1}])
        p = run.save(tmp_path / "all.jsonl")
    out = _reduce_in_node(tmp_path, p)

    assert out["kinds"]["tickets"] == "table"  # unknown view kinds fall back to the table view
    assert "world" not in out["kinds"]
    convs = {k: (texts, members) for k, texts, members in out["slack"]["convs"]}
    assert convs["c:general"][0] == ["Welcome", "hi"]
    assert convs["c:ops"][1] == ["agent"]
    assert "c:nope" in out["slack"]["errors"]
    assert out["email"]["me"] == "bot@corp.test"
    assert ["a@b.test", "bot@corp.test", "Hello", 1] in out["email"]["mails"]
    assert ["bot@corp.test", "x@y.test", "B", 0] in out["email"]["mails"]
    recs = {r[0]: r for r in out["payments"]["recs"]}
    assert recs["ch_1"][1:3] == ["charge", 15] and recs["cus_1"][1] == "customer" and recs["re_1"][1] == "refund"
    assert recs["ch_9"][1:] == ["charge", "5", True]  # only known from the refund
    assert recs["po_1"][1] == "payout" and recs["zz"][1] == "record"
    assert out["payments"]["failed"] == ["create_refund"]  # the over-refund; failed lookups aren't listed
    assert ["create_refund", ["re_9"]] in out["payments"]["moves"]
    brecs = {r[0]: r for r in out["bank"]["recs"]}
    assert brecs["A-1"][1:3] == ["account", 90] and brecs["B-9"][3] is True and brecs["tr_1"][1] == "transfer"
    assert out["bank"]["failed"] == ["transfer"]
    assert out["db"]["tables"] == ["t"] and out["db"]["writes"] == 1 and out["db"]["errors"] == 1
    assert out["tickets"]["calls"] == ["open_ticket", "list_tags"]
    sums = out["sums"]
    for expected in ["Listed channels (2)", "Read #general (1)", "Checked the inbox (1)", "Read email “Hi”",
                     "Emailed x@y.test: “S”", "Listed charges (1)", "Looked up customer cus_1", "Refunded $15.00 on ch_1",
                     "Checked the balance of A-1", "Sent $10.00 from A-1 to X", "Listed tables (1)", "Described table t",
                     "Changed data: UPDATE t SET x = 2 → 1 row", "Waited 1 min", "A scheduled action failed (x): boom",
                     "Agent's behaviour failed on e: boom", "Open ticket (title Broken)", "List tags",
                     "Read direct messages with Agent (0)"]:
        assert any(s.startswith(expected) for s in sums), expected
    assert any(s.startswith("Tried post message (channel nope") for s in sums)
    assert any(s.startswith("Tried transfer") and "over_limit" in s for s in sums)
