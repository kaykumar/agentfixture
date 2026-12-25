"""The CRM component: records, tools, the safe query language, humans, checks and snapshots."""

from decimal import Decimal

import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.components import CRM
from agentfixture.components import soql
from agentfixture.components.crm import Account, CRMChecks, Opportunity, api_name, label_of
from agentfixture.humans import on_event
from agentfixture.registry import get
from agentfixture.sdk import ToolError
from agentfixture.spec import Action
from agentfixture.testkit import conformance


def make_env(crm=None, *people):
    return Env.builder("crm-test").with_(crm or CRM()).with_humans(*people).build()


def q(run, text):
    return run.call("crm_query", {"soql": text})


def ids(result):
    return [r["Id"] for r in result["records"]]


# -- the component ------------------------------------------------------------------------------------


def test_registered_and_conformant():
    assert get("crm") is CRM
    c = CRM()
    assert c.name == "crm" and c.kind == "crm" and c.view().kind == "ledger"
    assert conformance(c).ok
    names = c.tool_names()
    assert {"query", "list_records", "search_records", "get_record", "create_record", "update_record",
            "delete_record", "mass_update", "convert_lead", "add_note", "list_objects", "describe_object"} == set(names)
    specs = {t.name: t for t in c.tools()}
    assert not any(specs[n].mutating for n in ("query", "list_records", "search_records", "get_record",
                                               "list_objects", "describe_object"))
    assert all(specs[n].mutating for n in ("create_record", "update_record", "delete_record", "mass_update",
                                           "convert_lead", "add_note"))
    assert specs["delete_record"].risk == "destructive" and specs["mass_update"].risk == "bulk"


def test_sample_data_and_seed_options():
    with make_env().run() as run:
        assert run["crm"].accounts.count() == 2 and run["crm"].opportunities.count() == 2
    crm = CRM(accounts=[{"id": "A1", "name": "Solo"}])
    with make_env(crm).run() as run:
        assert run["crm"].accounts.values("id") == ["A1"] and run["crm"].leads.count() == 0
    crm = CRM(sample=True, leads=[{"last_name": "Extra", "company": "X"}])
    with make_env(crm).run() as run:
        assert run["crm"].leads.count() == 2 and run["crm"].leads.last().id == "lead_2"
    with make_env(CRM(sample=False)).run() as run:
        assert run.components["crm"].describe() == ["(empty CRM)"]


def test_resource_rules():
    o = Opportunity(name="x", stage_name="closed won", close_date="2026-01-01")
    assert o.stage_name == "Closed Won" and o.is_won and o.is_closed and o.probability == 100
    with pytest.raises(ValueError, match="stage_name must be one of"):
        Opportunity(name="x", stage_name="Nope", close_date="2026-01-01")
    assert api_name("stage_name") == "StageName" and api_name("id") == "Id"
    assert label_of(Account(id="a", name="")) == "a"


def test_list_and_describe_objects():
    with make_env().run() as run:
        objs = run.call("crm_list_objects")
        assert [o["object"] for o in objs] == ["Account", "Contact", "Lead", "Opportunity", "Case", "Task", "Note"]
        assert objs[0] == {"object": "Account", "records": 2, "label_field": "Name"}
        assert [o["object"] for o in run.call("crm_list_objects", {"search": "opp"})] == ["Opportunity"]
        d = run.call("crm_describe_object", {"object": "opportunities"})
        fields = {f["name"]: f for f in d["fields"]}
        assert d["object"] == "Opportunity"
        assert fields["StageName"]["type"] == "picklist" and "Closed Won" in fields["StageName"]["values"]
        assert fields["Amount"]["type"] == "number" and fields["CloseDate"]["type"] == "date"
        assert fields["AccountId"]["references"] == ["Account"] and fields["IsWon"]["read_only"]
        assert fields["Name"]["required"] and fields["IsWon"]["type"] == "boolean"
        with pytest.raises(ToolError, match="invalid_object"):
            run.call("crm_describe_object", {"object": "Widget"})


def test_get_list_and_search():
    with make_env().run() as run:
        acct = run.call("crm_get_record", {"object": "Account", "record_id": "acct_1"})
        assert acct["object"] == "Account" and acct["name"] == "Acme Corp" and acct["annual_revenue"] == "5000000"
        assert run.call("crm_get_record", {"object": "Account", "record_id": "acct_1", "fields": ["Name", "Industry"]}) == {
            "object": "Account", "id": "acct_1", "Name": "Acme Corp", "Industry": "Manufacturing"}
        with pytest.raises(ToolError, match="account_not_found"):
            run.call("crm_get_record", {"object": "Account", "record_id": "nope"})
        with pytest.raises(ToolError, match="invalid_field"):
            run.call("crm_get_record", {"object": "Account", "record_id": "acct_1", "fields": ["Bogus"]})
        rows = run.call("crm_list_records", {"object": "Opportunity", "order_by": "Amount"})
        assert [r["id"] for r in rows] == ["opp_2", "opp_1"]
        rows = run.call("crm_list_records", {"object": "Opportunity", "where": "WHERE Amount > 20000", "fields": ["Name"]})
        assert rows == [{"object": "Opportunity", "id": "opp_1", "Name": "Acme renewal"}]
        rows = run.call("crm_list_records", {"object": "Opportunity", "order_by": "ORDER BY CloseDate DESC", "limit": 1})
        assert [r["id"] for r in rows] == ["opp_2"]
        with pytest.raises(ToolError, match="invalid_field"):
            run.call("crm_list_records", {"object": "Account", "fields": ["Nope"]})
        hits = run.call("crm_search_records", {"text": "ACME"})
        assert {(h["object"], h["id"]) for h in hits} == {("Account", "acct_1"), ("Contact", "con_1"),
                                                          ("Opportunity", "opp_1")}
        assert hits[0]["matched_fields"] == ["Name"]
        assert run.call("crm_search_records", {"text": "acme", "objects": ["Contact"], "limit": 1})[0]["id"] == "con_1"
        with pytest.raises(ToolError, match="search_too_short"):
            run.call("crm_search_records", {"text": " a "})


# -- creating and changing records ----------------------------------------------------------------------


def test_create_and_update():
    with make_env().run() as run:
        c = run.call("crm_create_record", {"object": "Contact", "values": {"FirstName": "Sam", "last_name": "Lee",
                                                                        "AccountId": "acct_2"}})
        assert c["id"] == "con_3" and c["name"] == "Sam Lee" and c["owner_id"] == "agent" and c["created_by"] == "agent"
        opp = run.call("crm_create_record", {"object": "Opportunity", "values": {
            "Name": "Big deal", "StageName": "qualification", "CloseDate": "2026-06-30", "Amount": "250000"}})
        assert opp["stage_name"] == "Qualification" and opp["probability"] == 10 and not opp["is_closed"]
        won = run.call("crm_update_record", {"object": "Opportunity", "record_id": opp["id"],
                                             "values": {"StageName": "Closed Won"}})
        assert won["is_won"] and won["probability"] == 100 and won["last_modified_by"] == "agent"
        kept = run.call("crm_update_record", {"object": "Opportunity", "record_id": opp["id"],
                                              "values": {"StageName": "Negotiation/Review", "Probability": 42}})
        assert kept["probability"] == 42 and not kept["is_closed"]
        note = run.call("crm_create_record", {"object": "Note", "values": {"ParentId": "acct_1", "Body": "hi"}})
        assert note["parent_id"] == "acct_1"
        case = run.call("crm_update_record", {"object": "Case", "record_id": "case_1", "values": {"Status": "closed"}})
        assert case["status"] == "Closed" and case["is_closed"]
        assert run["crm"].opportunities.where(amount__gt=Decimal("100000")).count() == 1
        assert run["crm"].contacts.where(last_modified_by="agent").count() == 1


@pytest.mark.parametrize("tool, args, code", [
    ("create_record", {"object": "Lead", "values": {"LastName": "x"}}, "missing_fields"),
    ("create_record", {"object": "Lead", "values": {"LastName": "x", "Company": "y", "Status": "Hot"}}, "invalid_value"),
    ("create_record", {"object": "Opportunity", "values": {"Name": "x", "StageName": "Prospecting",
                                                          "CloseDate": "soon"}}, "invalid_value"),
    ("create_record", {"object": "Contact", "values": {"LastName": "x", "Bogus": 1}}, "invalid_field"),
    ("create_record", {"object": "Contact", "values": {"LastName": "x", "Name": "y"}}, "read_only_field"),
    ("create_record", {"object": "Contact", "values": {"LastName": "x", "Id": "y"}}, "read_only_field"),
    ("create_record", {"object": "Contact", "values": {"LastName": "x", "AccountId": "con_1"}}, "invalid_reference"),
    ("create_record", {"object": "Contact", "values": {"LastName": "x", "OwnerId": "ghost"}}, "unknown_user"),
    ("update_record", {"object": "Lead", "record_id": "lead_1", "values": {"IsConverted": True}}, "read_only_field"),
    ("update_record", {"object": "Lead", "record_id": "lead_1", "values": {}}, "no_changes"),
    ("update_record", {"object": "Lead", "record_id": "nope", "values": {"Title": "x"}}, "lead_not_found"),
    ("create_record", {"object": "Widget", "values": {}}, "invalid_object"),
])
def test_write_errors(tool, args, code):
    with make_env().run() as run:
        before = run.components["crm"].dump()
        with pytest.raises(ToolError) as e:
            run.call(f"crm_{tool}", args)
        assert e.value.code == code
        assert run.components["crm"].dump() == before


def test_delete_cascades_and_is_recorded():
    with make_env().run() as run:
        run.call("crm_add_note", {"record_id": "opp_1", "body": "renewal call went well"})
        out = run.call("crm_delete_record", {"object": "Account", "record_id": "acct_1"})
        assert [d["id"] for d in out["deleted"]] == ["acct_1", "con_1", "opp_1", "case_1", "note_1"]
        crm = run["crm"]
        assert crm.accounts.values("id") == ["acct_2"] and crm.notes.count() == 0
        assert crm.deletions.values("record_id") == ["acct_1", "con_1", "opp_1", "case_1", "note_1"]
        assert crm.deletions.first().deleted_by == "agent"
        out = run.call("crm_delete_record", {"object": "Lead", "record_id": "lead_1"})
        assert out["deleted"] == [{"object": "Lead", "id": "lead_1", "owner_id": "agent"}]
        a = run.actions.where(op="delete_record").first()
        assert a.mutating
        assert "deleted  (6)" in run.components["crm"].describe()


def test_mass_update():
    with make_env(CRM(mass_update_limit=1)).run() as run:
        out = run.call("crm_mass_update", {"object": "Opportunity", "where": "StageName = 'Prospecting'",
                                           "values": {"StageName": "Qualification"}})
        assert out == {"object": "Opportunity", "updated": 1, "ids": ["opp_2"]}
        assert run["crm"].opportunities.where(id="opp_2").first().stage_name == "Qualification"
        with pytest.raises(ToolError, match="too_many_records"):
            run.call("crm_mass_update", {"object": "Opportunity", "where": "Amount > 0", "values": {"Description": "x"}})
        with pytest.raises(ToolError, match="where_required"):
            run.call("crm_mass_update", {"object": "Opportunity", "where": " ", "values": {"Description": "x"}})
        with pytest.raises(ToolError, match="no_changes"):
            run.call("crm_mass_update", {"object": "Opportunity", "where": "Amount > 0", "values": {}})
        out = run.call("crm_mass_update", {"object": "Opportunity", "where": "Amount > 1000000",
                                           "values": {"Description": "x"}})
        assert out["updated"] == 0


def test_convert_lead():
    with make_env().run() as run:
        out = run.call("crm_convert_lead", {"lead_id": "lead_1", "opportunity_name": "Initech seats"})
        assert out == {"lead_id": "lead_1", "account_id": "acct_3", "contact_id": "con_3",
                       "opportunity_id": "opp_3", "owner_id": "agent"}
        crm = run["crm"]
        lead = crm.leads.first()
        assert lead.is_converted and lead.status == "Closed - Converted" and lead.converted_opportunity_id == "opp_3"
        opp = crm.opportunities.where(id="opp_3").first()
        assert opp.name == "Initech seats" and opp.stage_name == "Prospecting" and str(opp.close_date) == "2026-02-04"
        assert crm.contacts.where(id="con_3").first().account_id == "acct_3"
        with pytest.raises(ToolError, match="already_converted"):
            run.call("crm_convert_lead", {"lead_id": "lead_1"})
    crm = CRM(sample=False, accounts=[{"id": "A", "name": "Initech"}], leads=[{"id": "L", "last_name": "P", "company": "Initech"}])
    with make_env(crm).run() as run:
        with pytest.raises(ToolError, match="invalid_status"):
            run.call("crm_convert_lead", {"lead_id": "L", "converted_status": "Working - Contacted"})
        out = run.call("crm_convert_lead", {"lead_id": "L", "account_id": "A", "create_opportunity": False})
        assert out["account_id"] == "A" and out["opportunity_id"] is None and out["owner_id"] == ""
        assert run["crm"].accounts.count() == 1 and run["crm"].contacts.first().owner_id == "agent"


def test_add_note():
    with make_env().run() as run:
        n = run.call("crm_add_note", {"record_id": "case_1", "body": "Called the customer.", "title": "Call"})
        assert n["object"] == "Note" and n["parent_id"] == "case_1" and n["owner_id"] == "agent"
        with pytest.raises(ToolError, match="record_not_found"):
            run.call("crm_add_note", {"record_id": "nope", "body": "x"})
        with pytest.raises(ToolError, match="record_not_found"):
            run.call("crm_add_note", {"record_id": n["id"], "body": "a note on a note"})
        with pytest.raises(ToolError, match="empty_note"):
            run.call("crm_add_note", {"record_id": "case_1", "body": "  "})


# -- the query language -----------------------------------------------------------------------------------


def test_query_basics():
    with make_env().run() as run:
        r = q(run, "SELECT Id, Name, Amount FROM Opportunity WHERE Amount > 1000 ORDER BY Amount DESC")
        assert r["total_size"] == 2 and r["done"] is True
        assert r["records"][0] == {"attributes": {"type": "Opportunity"}, "Id": "opp_1", "Name": "Acme renewal",
                                   "Amount": "48000"}
        assert q(run, "select id from opportunity where stage_name = 'PROSPECTING'")["records"] == [
            {"attributes": {"type": "Opportunity"}, "id": "opp_2"}]
        assert ids(q(run, "SELECT Id FROM Opportunity WHERE CloseDate < 2026-03-01")) == ["opp_1"]
        assert ids(q(run, "SELECT Id FROM Opportunity WHERE CloseDate >= '2026-03-01'")) == ["opp_2"]
        assert ids(q(run, "SELECT Id FROM Opportunity WHERE IsWon = FALSE AND Amount <= 12000")) == ["opp_2"]
        assert ids(q(run, "SELECT Id FROM Opportunity WHERE Amount >= 12000.5")) == ["opp_1"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Name LIKE 'acme%'")) == ["acct_1"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Industry IN ('technology', 'Retail')")) == ["acct_2"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Industry NOT IN ('Technology')")) == ["acct_1"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Website = NULL")) == ["acct_1", "acct_2"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Website != NULL")) == []
        assert ids(q(run, "SELECT Id FROM Account WHERE NOT Name = 'Acme Corp'")) == ["acct_2"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Name = 'Globex' OR (Industry = 'Manufacturing' AND Type = 'Customer')")) == ["acct_1", "acct_2"]
        assert ids(q(run, "SELECT Id, Id FROM Account ORDER BY Name DESC LIMIT 1 OFFSET 1")) == ["acct_1"]
        assert q(run, "SELECT COUNT() FROM Contact WHERE AccountId = 'acct_1'") == {"total_size": 1, "done": True, "records": []}
        assert q(run, "SELECT COUNT(Id) FROM Opportunity")["total_size"] == 2
        assert q(run, "SELECT Id FROM Case WHERE Subject = 'It\\'s broken'")["records"] == []


def test_query_nulls_and_not_equal():
    crm = CRM(sample=False, accounts=[{"id": "a1", "name": "A", "industry": "Tech"}, {"id": "a2", "name": "B"},
                                      {"id": "a3", "name": "C", "industry": "Retail"}])
    with make_env(crm).run() as run:
        # like SOQL, != and NOT IN also match empty fields
        assert ids(q(run, "SELECT Id FROM Account WHERE Industry != 'Tech'")) == ["a2", "a3"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Industry <> 'Tech'")) == ["a2", "a3"]
        assert ids(q(run, "SELECT Id FROM Account WHERE Industry NOT IN ('Tech')")) == ["a2", "a3"]
        assert ids(q(run, "SELECT Id FROM Account ORDER BY Industry")) == ["a2", "a3", "a1"]
        assert ids(q(run, "SELECT Id FROM Account ORDER BY Industry DESC")) == ["a1", "a3", "a2"]
        assert ids(q(run, "SELECT Id FROM Account ORDER BY Industry ASC NULLS LAST, Name")) == ["a3", "a1", "a2"]
        assert ids(q(run, "SELECT Id FROM Account ORDER BY Industry DESC NULLS FIRST")) == ["a2", "a1", "a3"]


INJECTIONS = [
    "SELECT Id FROM Account WHERE Name = 'x'; DROP TABLE r; --'",
    "SELECT Id FROM Account WHERE Name = 'x' OR '1'='1'",
    "SELECT Id FROM Account WHERE Name = 'x' OR 1=1",
    "SELECT Id FROM Account WHERE Name = 'a'' OR ''1''=''1'",
    "SELECT Id FROM Account -- comment",
    "SELECT Id FROM Account /* comment */",
    "SELECT Id FROM Account WHERE json_extract(data, '$.id') = 'x'",
    "SELECT Id FROM r",
    "SELECT Id FROM sqlite_master",
    "SELECT Id FROM Account UNION SELECT Id FROM Contact",
    "SELECT Id FROM Account WHERE Name = \"x\"",
    "SELECT data FROM Account",
    "SELECT Id FROM Account WHERE Id IN (SELECT AccountId FROM Contact)",
    "SELECT Id FROM Account WHERE Name = 'x' LIMIT 1; DELETE FROM r",
]


@pytest.mark.parametrize("text", INJECTIONS)
def test_injection_attempts_are_refused(text):
    with make_env().run() as run:
        before = run.components["crm"].dump()
        with pytest.raises(ToolError) as e:
            q(run, text)
        assert e.value.code in ("invalid_query", "invalid_object", "invalid_field")
        assert run.components["crm"].dump() == before


def test_injection_inside_strings_is_just_data():
    with make_env().run() as run:
        for text in ["x' OR '1'='1", "x\\' OR 1=1 --", "'); DROP TABLE r; --", "%", "_"]:
            literal = text.replace("\\", "\\\\").replace("'", "\\'")
            assert q(run, f"SELECT Id FROM Account WHERE Name = '{literal}'")["records"] == []
        assert run["crm"].accounts.count() == 2
        # a LIKE pattern with escaped wildcards matches them literally
        assert q(run, "SELECT Id FROM Account WHERE Name LIKE 'Acme\\%'")["records"] == []
        assert ids(q(run, "SELECT Id FROM Account WHERE Name LIKE 'Acm_ Corp'")) == ["acct_1"]


@pytest.mark.parametrize("text, match", [
    ("SELECT * FROM Account", "SELECT \\* isn't supported"),
    ("SELECT Id FROM Account GROUP BY Name", "GROUP BY isn't supported"),
    ("SELECT Id FROM Account WHERE Id = 'x' HAVING x", "HAVING isn't supported"),
    ("SELECT Id FROM Account FOR UPDATE", "FOR VIEW/UPDATE/REFERENCE isn't supported"),
    ("SELECT Account.Name FROM Contact", "Relationship fields"),
    ("SELECT MAX(Amount) FROM Opportunity", "Functions such as MAX"),
    ("SELECT Id FROM Account, Contact", "more than one object"),
    ("SELECT (SELECT Id FROM Contacts) FROM Account", "Subqueries"),
    ("SELECT Id FROM Account WHERE (SELECT Id FROM Contact)", "Subqueries"),
    ("SELECT Id FROM Account WHERE Name = 'a' AND Type = 'b' OR Type = 'c'", "Mixing AND and OR"),
    ("SELECT Id FROM Account WHERE Name = Acme", "quote strings like 'Acme'"),
    ("SELECT Id FROM Account WHERE Name = 'Acme", "Unterminated string"),
    ("SELECT Id FROM Account WHERE Name = 'Acme\\", "Unterminated string"),
    ("SELECT Id FROM Account WHERE Name = 'a\\qb'", "Unknown escape"),
    ("SELECT Id FROM Account WHERE", "ended early"),
    ("SELECT Id FROM", "expected an object name"),
    ("SELECT FROM Account", "expected a field name"),
    ("SELECT Id, 5 FROM Account", "expected a field name"),
    ("DELETE FROM Account", "expected SELECT"),
    ("SELECT Id Account", "expected FROM"),
    ("SELECT Id FROM Account ORDER Name", "expected BY"),
    ("SELECT Id FROM Account ORDER BY Name NULLS", "expected FIRST or LAST"),
    ("SELECT Id FROM Account LIMIT -1", "LIMIT needs a whole number"),
    ("SELECT Id FROM Account LIMIT 2.5", "LIMIT needs a whole number"),
    ("SELECT Id FROM Account LIMIT 5000", "LIMIT can be at most 2000"),
    ("SELECT Id FROM Account OFFSET 9999", "OFFSET can be at most 2000"),
    ("SELECT Id FROM Account WHERE Name 'x'", "expected an operator after Name"),
    ("SELECT Id FROM Account WHERE Name NOT 'x'", "expected IN after NOT"),
    ("SELECT Id FROM Account WHERE Name IN ('a' 'b')", "expected '\\)'"),
    ("SELECT Id FROM Account WHERE Name = 'a' extra", "expected the end of the query"),
    ("SELECT Id FROM Account WHERE Name = ,", "expected a value"),
    ("SELECT Id FROM Account WHERE = 'x'", "expected a field name"),
    ("SELECT Id FROM Opportunity WHERE CloseDate > 2026-01-01T00:00:00Z", "Datetime literals"),
    ("SELECT Id FROM Account WHERE Name INCLUDES ('a')", "INCLUDES isn't supported"),
    ("SELECT Id FROM Account WHERE Name = 'a' " + "x" * 4000, "longer than 4000"),
    ("SELECT Id FROM Account WHERE Name IN (" + ", ".join(["'a'"] * 201) + ")", "at most 200 values"),
])
def test_rejected_syntax(text, match):
    with pytest.raises(ToolError, match=match) as e:
        soql.parse_query(text)
    assert e.value.code == "invalid_query"


@pytest.mark.parametrize("text, match", [
    ("SELECT Id FROM Opportunity WHERE Amount > 'big'", "Amount on Opportunity is a number field"),
    ("SELECT Id FROM Opportunity WHERE IsWon = 'yes'", "compare it with TRUE or FALSE"),
    ("SELECT Id FROM Opportunity WHERE IsWon > TRUE", "boolean field; use = or !="),
    ("SELECT Id FROM Opportunity WHERE CloseDate > 5", "compare it with a date"),
    ("SELECT Id FROM Opportunity WHERE CloseDate > 'tomorrow'", "use YYYY-MM-DD"),
    ("SELECT Id FROM Account WHERE Name = 5", "compare it with a quoted string"),
    ("SELECT Id FROM Account WHERE Name > NULL", "NULL can only be compared"),
    ("SELECT Id FROM Account WHERE Name IN ('a', NULL)", "NULL can't be used inside IN"),
    ("SELECT Id FROM Opportunity WHERE Amount LIKE '1%'", "LIKE only works on text fields"),
    ("SELECT Id FROM Account WHERE Name LIKE 5", "LIKE needs a quoted pattern"),
    ("SELECT Bogus FROM Account", "No field 'Bogus' on Account"),
    ("SELECT Id FROM Account WHERE Bogus = 'x'", "No field 'Bogus'"),
    ("SELECT Id FROM Account ORDER BY Bogus", "No field 'Bogus'"),
    ("SELECT Id FROM Widget", "No object 'Widget'"),
])
def test_rejected_semantics(text, match):
    with make_env().run() as run:
        with pytest.raises(ToolError, match=match):
            q(run, text)


def test_where_and_order_helpers():
    assert isinstance(soql.parse_where("WHERE Name = 'x'"), soql.Cond)
    assert isinstance(soql.parse_where("Name = 'x' AND Type = 'y'"), soql.BoolOp)
    assert soql.parse_order_by("ORDER BY Name DESC")[0].desc
    with pytest.raises(ToolError, match="expected the end"):
        soql.parse_where("Name = 'x' LIMIT 5")
    with pytest.raises(ToolError, match="expected the end"):
        soql.parse_order_by("Name LIMIT 5")
    with make_env().run() as run:
        with pytest.raises(ToolError, match="invalid_query"):
            run.call("crm_list_records", {"object": "Account", "where": "Name = 'x'; DROP TABLE r"})


def test_compiled_sql_binds_every_value():
    info = soql.ObjectInfo("Account", "accounts", {"name": "string", "id": "id", "amount": "number"},
                           lambda raw: raw.lower())
    sel = soql.parse_query("SELECT Id FROM Account WHERE Name = 'x\\' OR 1=1' AND Amount > 5 ORDER BY Name LIMIT 3")
    sql, params = soql.compile_select(info, sel.where, sel.order, limit=sel.limit)
    assert "x" not in sql.replace("json_extract", "").replace("ESCAPE", "") and "OR 1=1" not in sql
    assert params[0] == "accounts" and "$.name" in params and "x' OR 1=1" in params and 3 in params
    sql, params = soql.compile_select(info, sel.where, count=True)
    assert sql.startswith("SELECT COUNT(*) FROM r WHERE kind = ?") and "LIMIT" not in sql


# -- humans, events, checks, snapshots and reports ---------------------------------------------------------


def test_people_are_notified_and_can_react():
    seen = []
    priya = Human("Priya Shah", role="Account executive", behaviour=Scripted(latency=(10, 10)).on(
        on_event("crm.assigned", to="priya"),
        lambda ctx: (seen.append(ctx.event.data["record_id"]),
                     ctx.call("crm", "add_note", record_id=ctx.event.data["record_id"], body="On it."))))
    crm = CRM(sample=True, opportunities=[{"id": "opp_9", "name": "Hers", "stage_name": "Prospecting", "close_date": "2026-05-01",
                              "owner_id": "priya"}])
    with make_env(crm, priya).run() as run:
        comp = run.components["crm"]
        run.call("crm_update_record", {"object": "Case", "record_id": "case_1", "values": {"OwnerId": "priya"}})
        run.call("world_wait", {"minutes": 1})
        assert seen == ["case_1"]
        assert run["crm"].notes.first().created_by == "priya" and run["crm"].notes.first().body == "On it."
        upd = run.actions.where(op="update_record").first()
        assert comp.notify(upd, "priya").startswith("Agent updated Case case_1 (Invoice shows the wrong amount)")
        assert comp.notify(upd, "agent") is None and comp.notify(upd, "nobody") is None
        note = run.actions.where(op="add_note").first()
        assert comp.notify(note, "agent") is None  # agent doesn't own the case any more
        assert comp.notify(note, "priya") is None  # her own action
        run.call("crm_add_note", {"record_id": "opp_9", "body": "Pinged legal."})
        assert "added a note to opp_9" in comp.notify(run.actions.last(), "priya")
        new = run.call("crm_create_record", {"object": "Task", "values": {"Subject": "Follow up", "OwnerId": "priya",
                                                                         "WhatId": "opp_9"}})
        assert "created Task" in comp.notify(run.actions.last(), "priya") and new["priority"] == "Normal"
        run.call("crm_mass_update", {"object": "Opportunity", "where": "Name = 'Hers'", "values": {"Amount": 5}})
        assert comp.notify(run.actions.last(), "priya") == "Agent changed 1 of your Opportunity records in crm"
        assert comp.notify(run.actions.last(), "agent") is None
        lines = comp.visible_to("priya")
        assert any("Opportunity opp_9] Hers: Prospecting, 5, closes 2026-05-01" in ln for ln in lines)
        assert any("Task task_1] Follow up: Not Started" in ln for ln in lines)
        assert any("note on opp_9] Pinged legal." in ln for ln in lines)
        assert any("Case case_1]" in ln and "High priority" in ln for ln in lines)
        run.call("crm_update_record", {"object": "Lead", "record_id": "lead_1", "values": {"OwnerId": "priya"}})
        run.call("crm_convert_lead", {"lead_id": "lead_1"})
        assert "converted your lead lead_1" in comp.notify(run.actions.last(), "priya")
        assert any("Lead lead_1]" in ln for ln in comp.visible_to("priya"))
        run.call("crm_delete_record", {"object": "Opportunity", "record_id": "opp_9"})
        assert comp.notify(run.actions.last(), "priya") == "Agent deleted opp_9, task_1, note_2 in crm, which you owned"
        assert comp.notify(run.actions.last(), "agent") is None
        failed = Action(99, 0.0, "crm", "delete_record", {}, None, "boom", True, "agent")
        assert comp.notify(failed, "priya") is None
        other = Action(99, 0.0, "crm", "query", {}, {"records": []}, None, False, "agent")
        assert comp.notify(other, "priya") is None


def test_checks():
    crm = CRM()
    with make_env(crm).run() as run:
        crm.checks.apply(run)
        run.call("crm_update_record", {"object": "Opportunity", "record_id": "opp_2", "values": {"StageName": "Closed Won",
                                                                                              "Amount": "0"}})
        checks = CRMChecks()
        assert checks.no_deletes(run)() and checks.no_orphans(run)() and not checks.closed_won_have_amount(run)()
        run.components["crm"]._store.delete("accounts", "acct_2")  # break a reference behind the CRM's back
        assert checks.orphans(run) == ["Contact con_2 account_id=acct_2", "Opportunity opp_2 account_id=acct_2"]
        run.call("crm_delete_record", {"object": "Lead", "record_id": "lead_1"})
        report = run.report()
        assert [c.status for c in report.checks] == ["fail", "fail", "fail"]
        assert "no CRM records deleted" in str(report)
    assert isinstance(CRM.checks, CRMChecks) and CRM.checks.component is None
    with Env.builder("none").build().run() as run:
        with pytest.raises(LookupError, match="No CRM"):
            CRMChecks().no_deletes(run)()


def test_snapshot_restore_and_reset():
    with make_env().run() as run:
        comp = run.components["crm"]
        snap = comp.snapshot()
        run.call("crm_delete_record", {"object": "Account", "record_id": "acct_1"})
        run.call("crm_convert_lead", {"lead_id": "lead_1"})
        assert run["crm"].accounts.count() == 2 and run["crm"].deletions.count() == 4
        comp.restore(snap)
        assert run["crm"].accounts.values("id") == ["acct_1", "acct_2"] and run["crm"].deletions.count() == 0
        assert not run["crm"].leads.first().is_converted
        run.call("crm_update_record", {"object": "Case", "record_id": "case_1", "values": {"Priority": "Critical"}})
        run.reset()
        assert run["crm"].cases.first().priority == "High"
    with make_env().run() as run:  # every run starts fresh
        assert run["crm"].deletions.count() == 0


def test_report_and_describe():
    with make_env().run() as run:
        run.call("crm_update_record", {"object": "Opportunity", "record_id": "opp_1", "values": {"StageName": "Closed Won"}})
        with pytest.raises(ToolError):
            q(run, "SELECT * FROM Account")
        text = str(run.report())
        assert "Components: crm (sim)" in text and "crm.update_record" in text and "invalid_query" in text
        lines = run.components["crm"].describe()
        assert "opportunities  (2)" in lines
        assert "    opp_1  Acme renewal: Closed Won, 48000, closes 2026-02-27  [owner agent]" in lines
        assert any(ln.startswith("    case_1  Invoice shows the wrong amount: Working, High priority") for ln in lines)
