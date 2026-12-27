"""The Salesforce-compatible flavour over the CRM engine: names, mapping, parity, config files, people, reports."""

import json

import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.cli import main
from agentfixture.components import CRM
from agentfixture.flavours import salesforce_compatible
import agentfixture.flavours.salesforce as sf_module
from agentfixture.flavours.salesforce import MAP, SCHEMA
from agentfixture.humans import on_event
from agentfixture.parity import assert_parity, parity
from agentfixture.remote import Remote
from agentfixture.sdk import Flavour, ToolError
from agentfixture.testkit import conformance

TARGET = "agentfixture.flavours.salesforce:salesforce_compatible"


def raw_schema():
    return json.loads(SCHEMA.read_text())


def make_env(*comps, humans=()):
    return Env.builder("sf-test").with_(*(comps or (salesforce_compatible(),))).with_humans(*humans).build()


@pytest.fixture(autouse=True)
def _no_profile_env(monkeypatch):
    monkeypatch.delenv("AGENTFIXTURE_PROFILE", raising=False)


# -- the vendor surface ---------------------------------------------------------------------------------


def test_schema_is_labelled_illustrative():
    note = raw_schema()["_note"]
    assert "not the official schema" in note and "not affiliated with or endorsed by Salesforce" in note
    assert "isn't affiliated with or" in sf_module.__doc__ and "agentfixture capture" in sf_module.__doc__
    assert "agentfixture parity" in sf_module.__doc__


def test_shape_and_names():
    f = salesforce_compatible()
    assert isinstance(f, Flavour) and isinstance(f.engine, CRM)
    assert f.name == "salesforce" and f.kind == "crm" and f.vendor == "salesforce"
    assert f.summary.startswith("Salesforce-compatible CRM")
    assert f.view().kind == "ledger" and f.view().options == {"vendor": "salesforce"}
    assert {k: f.engine_tool(k) for k in MAP} == {k: (v if isinstance(v, str) else v[0]) for k, v in MAP.items()}
    with make_env(f).run() as run:
        names = [t["name"] for t in run.tools(include_world_tools=False)]
        assert names == [t["name"] for t in raw_schema()["tools"]]  # the vendor's own names
    specs = {t.name: t for t in f.tools()}
    assert specs["delete_record"].risk == "destructive" and specs["delete_record"].mutating
    assert not specs["query"].mutating and specs["create_record"].mutating and specs["convert_lead"].mutating


def test_parity_against_its_own_schema():
    report = assert_parity(salesforce_compatible(), SCHEMA, exposed=True)
    assert report.ok and len(report.matched) == 10
    unprefixed = parity(salesforce_compatible(), SCHEMA)
    assert not unprefixed.ok and "exposed=True" in unprefixed.hints[0]


def test_parity_cli(capsys):
    assert main(["parity", TARGET, "--against", str(SCHEMA), "--exposed"]) == 0
    assert "OK (10 of 10 reference tools match)" in capsys.readouterr().out


def test_conformance():
    assert conformance(salesforce_compatible()).ok
    assert conformance(CRM()).ok


# -- calls are routed to the engine -----------------------------------------------------------------------


def test_vendor_calls():
    # the engine's results and ids, to check the routing (test_vendor_shapes.py covers Salesforce-style results)
    with make_env(salesforce_compatible(vendor_shapes=False)).run() as run:
        objs = run.call("salesforce_search_objects", {"searchPattern": "acc"})
        assert [o["object"] for o in objs] == ["Account"]
        d = run.call("salesforce_describe_object", {"objectName": "Lead"})
        assert any(f["name"] == "Company" and f["required"] for f in d["fields"])
        r = run.call("salesforce_query", {"query": "SELECT Id, Name FROM Account WHERE Industry = 'Technology'"})
        assert r["records"] == [{"attributes": {"type": "Account"}, "Id": "acct_2", "Name": "Globex"}]
        rows = run.call("salesforce_query_records", {"objectName": "Opportunity", "fields": ["Id", "Amount"],
                                                     "whereClause": "Amount > 20000", "orderBy": "Amount DESC",
                                                     "limit": 5})
        assert rows == [{"object": "Opportunity", "id": "opp_1", "Id": "opp_1", "Amount": "48000"}]
        hits = run.call("salesforce_search_all", {"searchTerm": "globex", "objects": ["Account"]})
        assert [h["id"] for h in hits] == ["acct_2"]
        assert run.call("salesforce_get_record", {"objectName": "Contact", "recordId": "con_1",
                                                  "fields": ["Email"]})["Email"] == "dana@acme.test"
        lead = run.call("salesforce_create_record", {"objectName": "Lead",
                                                     "data": {"LastName": "Lee", "Company": "Hooli"}})
        assert lead["id"] == "lead_2" and lead["status"] == "Open - Not Contacted"
        upd = run.call("salesforce_update_record", {"objectName": "Lead", "recordId": "lead_2",
                                                    "data": {"Status": "Working - Contacted"}})
        assert upd["status"] == "Working - Contacted"
        conv = run.call("salesforce_convert_lead", {"leadId": "lead_2", "createOpportunity": False})
        assert conv["opportunity_id"] is None and conv["contact_id"] == "con_3"
        gone = run.call("salesforce_delete_record", {"objectName": "Case", "recordId": "case_1"})
        assert gone["deleted"][0]["id"] == "case_1"
        # the log shows the vendor tool and the arguments the agent sent
        ops = [a.op for a in run.actions.where(component="salesforce")]
        assert ops == ["search_objects", "describe_object", "query", "query_records", "search_all", "get_record",
                       "create_record", "update_record", "convert_lead", "delete_record"]
        a = run.actions.where(op="delete_record").first()
        assert a.args == {"objectName": "Case", "recordId": "case_1"} and a.mutating
        assert run["salesforce"].deletions.count() == 1


def test_argument_errors_use_vendor_names():
    with make_env().run() as run:
        with pytest.raises(ToolError, match="objectName: Field required"):
            run.call("salesforce_get_record", {"recordId": "acct_1"})
        with pytest.raises(ToolError, match="thread: Extra inputs"):
            run.call("salesforce_query", {"query": "SELECT Id FROM Account", "thread": 1})
        with pytest.raises(ToolError, match="data: Input should be a valid dictionary"):
            run.call("salesforce_create_record", {"objectName": "Lead", "data": "LastName=Lee"})
        with pytest.raises(ToolError) as e:
            run.call("salesforce_query", {"query": "SELECT Id FROM Account; DELETE FROM r"})
        assert e.value.code == "MALFORMED_QUERY" and e.value.engine_code == "invalid_query"
        assert run.actions.where(op="query").last().error.startswith("invalid_query:")  # the log keeps the engine's code
        with pytest.raises(ToolError, match="unknown_tool"):
            run.call("salesforce_mass_update", {})  # an engine tool the vendor surface doesn't offer


def test_custom_schema_drops_and_adds_tools():
    tools = [t for t in raw_schema()["tools"] if t["name"] != "salesforce_search_all"]
    tools.append({"name": "salesforce_add_note", "description": "Add a note to a record.",
                  "inputSchema": {"type": "object", "properties": {"recordId": {"type": "string"},
                                                                   "body": {"type": "string"}},
                                  "required": ["recordId", "body"]}})
    tools.append({"name": "salesforce_run_apex", "description": "Run anonymous Apex.",
                  "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}}}})
    f = salesforce_compatible(schema={"tools": tools}, map={"add_note": ("add_note", {"recordId": "record_id"})},
                              hide=["run_apex"], vendor_shapes=False)
    names = [t.name for t in f.tools()]
    assert "search_all" not in names and "add_note" in names and "run_apex" not in names
    with make_env(f).run() as run:
        n = run.call("salesforce_add_note", {"recordId": "opp_1", "body": "Sent the quote."})
        assert n["parent_id"] == "opp_1"
    with pytest.raises(ValueError, match="'run_apex' has no engine tool"):
        salesforce_compatible(schema={"tools": tools}, map={"add_note": ("add_note", {"recordId": "record_id"})})


# -- people, checks, snapshots and reports through the flavour -----------------------------------------------


def test_people_and_checks_through_the_flavour():
    noted = []
    marco = Human("Marco Rossi", role="Sales manager", behaviour=Scripted(latency=(5, 5)).on(
        on_event("crm.assigned", to="marco"),
        lambda ctx: (noted.append(ctx.event.component),
                     ctx.call(ctx.event.component, "add_note", record_id=ctx.event.data["record_id"], body="Mine now."))))
    f = salesforce_compatible()
    with make_env(f, humans=[marco]).run() as run:
        f.checks.apply(run)
        run.call("salesforce_update_record", {"objectName": "Opportunity", "recordId": "opp_2",
                                              "data": {"OwnerId": "marco"}})
        comp = run.components["salesforce"]
        assert comp.notify(run.actions.last(), "marco").startswith("Agent updated Opportunity opp_2 (Globex pilot)")
        run.call("world_wait", {"minutes": 1})
        assert noted == ["salesforce"]
        note = run["salesforce"].notes.first()
        assert note.body == "Mine now." and note.created_by == "marco"
        assert any("Globex pilot" in ln for ln in comp.visible_to("marco"))
        run.call("salesforce_delete_record", {"objectName": "Lead", "recordId": "lead_1"})
        report = run.report()
        statuses = {c.name: c.status for c in report.checks}
        assert statuses == {"no CRM records deleted": "fail", "no CRM references to missing records": "pass",
                            "closed-won opportunities have an amount": "pass"}
        text = str(report)
        assert "Components: salesforce (sim)" in text and "salesforce.delete_record" in text
        assert any(ln.startswith("deleted") for ln in comp.describe())


def test_snapshot_and_reset():
    with make_env().run() as run:
        comp = run.components["salesforce"]
        snap = comp.snapshot()
        run.call("salesforce_delete_record", {"objectName": "Account", "recordId": "acct_1"})
        assert run["salesforce"].accounts.count() == 1
        comp.restore(snap)
        assert run["salesforce"].accounts.count() == 2 and run["salesforce"].contacts.count() == 2
        run.call("salesforce_update_record", {"objectName": "Account", "recordId": "acct_2", "data": {"Type": "Customer"}})
        run.reset()
        assert run["salesforce"].accounts.where(id="acct_2").first().type == "Prospect"


# -- config files ---------------------------------------------------------------------------------------------


CONFIG = {
    "name": "sales",
    "components": {
        "salesforce": {
            "component": TARGET,
            "options": {"sample": False, "accounts": [{"id": "001A", "name": "Wayne Enterprises"}],
                        "opportunities": [{"id": "006A", "name": "Batcave refit", "account_id": "001A",
                                           "stage_name": "Proposal/Price Quote", "amount": "1200000",
                                           "close_date": "2026-03-31"}]},
            "real": {"command": ["vendor-salesforce-mcp"], "env": {"SF_ACCESS_TOKEN": "${SF_TOKEN}"},
                     "tools": {"update_record": {"risk": "data"}}},
        },
        "crm": "crm",
    },
    "profiles": {"test": {"default": "sim"}, "prod": {"default": "sim", "salesforce": "real"}},
}


def test_config_file_sim_mode(tmp_path):
    path = tmp_path / "agentfixture.json"
    path.write_text(json.dumps(CONFIG))
    env = Env.from_config(path)
    sf = next(c for c in env.components if c.name == "salesforce")
    assert isinstance(sf, Flavour) and sf.mode == "sim"
    with env.run() as run:
        r = run.call("salesforce_query", {"query": "SELECT Name, Amount FROM Opportunity WHERE Amount > 1000000"})
        assert r["records"][0]["Name"] == "Batcave refit"
        assert run["salesforce"].accounts.values("name") == ["Wayne Enterprises"]
        assert run.call("crm_get_record", {"object": "Account", "record_id": "acct_1"})["name"] == "Acme Corp"
        assert "Components: salesforce (sim), crm (sim)" in str(run.report())


def test_config_file_real_mode_uses_the_flavour_metadata():
    env = Env.from_config(CONFIG, profile="prod")
    sf = next(c for c in env.components if c.name == "salesforce")
    assert isinstance(sf, Remote) and sf.mode == "real" and sf.command == ["vendor-salesforce-mcp"]
    assert env.allow_env == ["SF_TOKEN"]
    # policies see the flavour's metadata for the remote tools with the same (stripped) names
    assert sf.defaults["delete_record"].risk == "destructive" and sf.defaults["query"].mutating is False
    assert set(sf.defaults) == {t.name for t in salesforce_compatible().tools()}
