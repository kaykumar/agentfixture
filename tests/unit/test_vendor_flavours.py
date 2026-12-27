"""The built-in Slack, Teams and Salesforce flavours return vendor-shaped results, ids and errors by default."""

import json
import re
import uuid

import pytest

from agentfixture import Env, Human, Scripted
from agentfixture.flavours import salesforce_compatible, slack_compatible, teams_compatible
from agentfixture.flavours.salesforce import KEY_PREFIX, sf_field
from agentfixture.flavours.slack import SHAPE as SLACK_SHAPE
from agentfixture.humans import message, reply
from agentfixture.parity import assert_parity
from agentfixture.sdk import ToolError
from agentfixture.sdk.vendor import ShapeContext, is_salesforce_id
from agentfixture.testkit import conformance

import agentfixture.flavours.salesforce as sf_module
import agentfixture.flavours.slack as slack_module
import agentfixture.flavours.teams as teams_module


def env(*comps, humans=()):
    return Env.builder("t").with_(*comps).with_humans(*humans).build()


@pytest.fixture(autouse=True)
def _no_profile_env(monkeypatch):
    monkeypatch.delenv("AGENTFIXTURE_PROFILE", raising=False)


@pytest.mark.parametrize("module, factory", [(slack_module, slack_compatible), (teams_module, teams_compatible),
                                             (sf_module, salesforce_compatible)])
def test_shapes_keep_parity_and_conformance(module, factory):
    assert factory().shape is module.SHAPE or factory().shape.ids == module.SHAPE.ids
    assert factory(vendor_shapes=False).shape is None
    assert_parity(factory(), module.SCHEMA, exposed=True)
    assert conformance(factory()).ok
    assert "vendor_shapes=False" in module.__doc__


# -- Slack -------------------------------------------------------------------------------------------------------

SLACK_CHANNEL = r"C0[A-Z0-9]{9}"
SLACK_USER = r"U0[A-Z0-9]{9}"
SLACK_TS = r"\d{10}\.\d{6}"


def test_slack_results():
    dana = Human("Dana Whitfield", handle="dana", role="Support lead", email="dana@acme.test")
    f = slack_compatible(["general", "ops"], members={"ops": ["agent"]})
    with env(f, humans=[dana]).run(seed=5) as run:
        channels = run.call("slack_list_channels")
        assert channels["ok"] is True and channels["response_metadata"] == {"next_cursor": ""}
        general, ops = channels["channels"]
        assert re.fullmatch(SLACK_CHANNEL, general["id"]) and general["name"] == "general"
        assert general["num_members"] == 2 and ops["num_members"] == 1 and general["is_member"]
        assert general["topic"] == {"value": ""}

        users = run.call("slack_get_users")["members"]
        assert [u["name"] for u in users] == ["agent", "dana"]
        me, d = users
        assert re.fullmatch(SLACK_USER, d["id"]) and d["real_name"] == "Dana Whitfield" and not d["is_bot"]
        assert d["profile"] == {"real_name": "Dana Whitfield", "display_name": "dana", "title": "Support lead",
                                "email": "dana@acme.test"}
        assert me["is_bot"]

        # mentions written Slack's way reach the engine, and come back Slack's way
        posted = run.call("slack_post_message", {"channel_id": general["id"], "text": f"<@{d['id']}> refund ok?"})
        assert posted["ok"] and posted["channel"] == general["id"] and re.fullmatch(SLACK_TS, posted["ts"])
        assert posted["message"] == {"type": "message", "user": me["id"], "text": f"<@{d['id']}> refund ok?",
                                     "ts": posted["ts"]}
        stored = run["slack"].messages.first()
        assert stored.mentions == ["dana"] and stored.channel == "general"
        run.call_as("human:dana", "slack", "post_message", {"channel": "general", "text": "@agent yes, go"})
        history = run.call("slack_get_channel_history", {"channel_id": general["id"]})
        assert history["has_more"] is False and [m["user"] for m in history["messages"]] == [me["id"], d["id"]]
        assert history["messages"][1]["text"] == f"<@{me['id']}> yes, go"
        assert history["messages"][0]["ts"] < history["messages"][1]["ts"]
        # a channel's name still works
        assert len(run.call("slack_get_channel_history", {"channel_id": "general", "limit": 1})["messages"]) == 1

        dm = run.call("slack_send_direct_message", {"user_id": d["id"], "text": "thanks"})
        assert re.fullmatch(r"D0[A-Z0-9]{9}", dm["channel"]) and dm["message"]["text"] == "thanks"
        assert run.call("slack_send_direct_message", {"user_id": "dana", "text": "again"})["channel"] == dm["channel"]
        assert run["slack"].messages.where(to="dana").count() == 2


def test_slack_errors():
    f = slack_compatible(["general", "ops"], members={"ops": ["dana"]})
    with env(f, humans=[Human("Dana", handle="dana")]).run() as run:
        r = run.handle("slack_post_message", {"channel_id": "C0NOTACHAN1", "text": "x"})
        assert r.is_error and json.loads(r.content) == {
            "ok": False, "error": "channel_not_found",
            "response_metadata": {"messages": ["[ERROR] No channel 'C0NOTACHAN1'. Use list_channels to see your channels."]}}
        for args, code in [({"channel_id": "ops", "text": "x"}, "not_in_channel"),
                           ({"channel_id": "general", "text": " "}, "no_text"),
                           ({"channel_id": "general"}, "invalid_arguments")]:
            assert json.loads(run.handle("slack_post_message", args).content)["error"] == code
        assert json.loads(run.handle("slack_send_direct_message", {"user_id": "U0NOBODY000", "text": "x"}).content)[
            "error"] == "user_not_found"
        assert json.loads(run.handle("slack_send_direct_message", {"user_id": "agent", "text": "x"}).content)[
            "error"] == "invalid_arguments"
        with pytest.raises(ToolError) as e:
            run.components["slack"].call("chat_postMessage", {})
        assert e.value.code == "unknown_method"


def test_slack_thread_ts_and_message_time():
    f = slack_compatible()
    with env(f).run(seed=1) as run:
        run.call("world_wait", {"minutes": 2})
        posted = run.call("slack_post_message", {"channel_id": "general", "text": "x"})
        seconds = int(run.clock.at(run["slack"].messages.first().at).timestamp())
        assert posted["ts"] == f"{seconds}.000001"
        # the engine's replies (from engines that thread) carry Slack's thread_ts
        cx = ShapeContext(run.components["slack"], "get_channel_history")
        shaped = SLACK_SHAPE.results["get_channel_history"](
            [{"id": "msg_1", "author": "agent", "text": "x"}, {"id": "msg_9", "author": "agent", "text": "y",
                                                               "reply_to": "msg_1"}], cx)
        assert shaped["messages"][1]["thread_ts"] == posted["ts"]
        assert re.fullmatch(SLACK_TS, shaped["messages"][1]["ts"])


def test_slack_engine_results_on_request():
    with env(slack_compatible(vendor_shapes=False)).run() as run:
        assert run.call("slack_post_message", {"channel_id": "general", "text": "x"})["channel"] == "general"
        assert json.loads(run.handle("slack_post_message", {"channel_id": "x", "text": "x"}).content)["error"] == (
            "channel_not_found")


# -- Microsoft Teams ---------------------------------------------------------------------------------------------

TEAMS = {"Support": ["general", "refunds"], "Eng": ["ops"]}


def _is_guid(v):
    return uuid.UUID(v).version == 4 and str(uuid.UUID(v)) == v


def test_teams_results_and_round_trips():
    dana = Human("Dana", handle="dana", role="Support lead")
    f = teams_compatible(TEAMS, members={"Eng/ops": ["agent"]})
    with env(f, humans=[dana]).run(seed=2) as run:
        teams = run.call("teams_list_joined_teams")["value"]
        assert [t["displayName"] for t in teams] == ["Support", "Eng"] and all(_is_guid(t["id"]) for t in teams)
        support = teams[0]["id"]
        channels = run.call("teams_list_channels", {"team_id": support})["value"]
        assert [c["displayName"] for c in channels] == ["general", "refunds"]
        assert all(re.fullmatch(r"19:[0-9a-f]{32}@thread\.tacv2", c["id"]) for c in channels)
        assert channels[0]["membershipType"] == "standard"
        refunds = channels[1]["id"]

        sent = run.call("teams_send_channel_message", {"team_id": support, "channel_id": refunds,
                                                       "content": "refund for @dana?"})
        assert re.fullmatch(r"\d{13}", sent["id"]) and sent["replyToId"] is None
        assert sent["body"] == {"contentType": "text", "content": "refund for @dana?"}
        assert sent["channelIdentity"] == {"teamId": support, "channelId": refunds}
        assert sent["createdDateTime"].endswith("Z") and sent["messageType"] == "message"
        assert sent["from"]["user"]["displayName"] == "Agent" and _is_guid(sent["from"]["user"]["id"])
        assert [m["mentioned"]["user"]["displayName"] for m in sent["mentions"]] == ["Dana"]

        r1 = run.call("teams_reply_to_channel_message", {"team_id": support, "channel_id": refunds,
                                                         "message_id": sent["id"], "content": "yes"})
        assert r1["replyToId"] == sent["id"]
        got = run.call("teams_get_channel_message", {"team_id": "Support", "channel_id": "refunds",
                                                     "message_id": sent["id"]})  # engine names still work
        assert got["id"] == sent["id"] and [r["body"]["content"] for r in got["replies"]] == ["yes"]
        listed = run.call("teams_list_channel_messages", {"team_id": support, "channel_id": refunds, "top": 5})
        assert [m["id"] for m in listed["value"]] == [sent["id"], r1["id"]]

        users = run.call("teams_list_users")["value"]
        dana_id = next(u["id"] for u in users if u["displayName"] == "Dana")
        assert users[1] == {"id": dana_id, "displayName": "Dana", "jobTitle": "Support lead",
                            "mail": "dana@example.test", "userPrincipalName": "dana@example.test"}
        members = run.call("teams_list_team_members", {"team_id": support})["value"]
        assert [m["userId"] for m in members] == [u["id"] for u in users]
        assert members[0]["@odata.type"] == "#microsoft.graph.aadUserConversationMember"

        dm = run.call("teams_send_chat_message", {"chat_id": dana_id, "content": "hi Dana"})  # a user id as chat id
        assert re.fullmatch(r"19:[0-9a-f]{32}@unq\.gbl\.spaces", dm["chatId"]) and dm["mentions"] == []
        run.call_as("human:dana", "teams", "send_dm", {"to": "agent", "text": "hello back"})
        chats = run.call("teams_list_chats")["value"]
        assert [c["id"] for c in chats] == [dm["chatId"]] and chats[0]["chatType"] == "oneOnOne"
        assert chats[0]["members"] == [{"displayName": "Dana", "userId": dana_id}]
        assert chats[0]["lastMessagePreview"]["body"]["content"] == "hello back"
        thread = run.call("teams_list_chat_messages", {"chat_id": dm["chatId"]})["value"]
        assert [m["body"]["content"] for m in thread] == ["hi Dana", "hello back"]
        assert all(m["chatId"] == dm["chatId"] for m in thread)
        # the engine's records and the log keep the engine's view
        assert run["teams"].messages.where(channel="Support/refunds").count() == 2
        logged = run.actions.where(op="send_channel_message").first()
        assert logged.args["team_id"] == support and logged.result["channel"] == "Support/refunds"


@pytest.mark.parametrize("tool, args, code, inner", [
    ("teams_list_channels", {"team_id": "Nope"}, "NotFound", "teamNotFound"),
    ("teams_list_channels", {"team_id": "Eng"}, "Forbidden", "notAMember"),
    ("teams_send_channel_message", {"team_id": "Support", "channel_id": "zzz", "content": "x"}, "NotFound",
     "channelNotFound"),
    ("teams_send_channel_message", {"team_id": "Support", "channel_id": "general", "content": " "}, "BadRequest",
     "emptyMessage"),
    ("teams_get_channel_message", {"team_id": "Support", "channel_id": "general", "message_id": "1"}, "NotFound",
     "messageNotFound"),
    ("teams_send_chat_message", {"chat_id": "ghost", "content": "x"}, "NotFound", "unknownPerson"),
    ("teams_list_channel_messages", {"team_id": "Support", "channel_id": "general", "top": "x"}, "BadRequest",
     "invalidArguments"),
])
def test_teams_errors(tool, args, code, inner):
    f = teams_compatible(TEAMS, members={"Eng/ops": ["someone"]})
    with env(f).run() as run:
        r = run.handle(tool, args)
        body = json.loads(r.content)
        assert r.is_error and body["error"]["code"] == code and body["error"]["innerError"] == {"code": inner}
        assert body["error"]["message"]


def test_teams_unknown_tool_error():
    with env(teams_compatible()).run() as run:
        with pytest.raises(ToolError) as e:
            run.components["teams"].call("nope", {})
        assert e.value.code == "UnknownError" and e.value.body["error"]["innerError"] == {"code": "unknownTool"}


def test_teams_people_react_with_vendor_shapes_on():
    priya = Human("Priya", handle="priya", behaviour=Scripted(latency=(30, 30)).on(
        message("Support/refunds"), reply("On it.")))
    f = teams_compatible(TEAMS, members={"Support/refunds": ["agent", "priya"]})
    with env(f, humans=[priya]).run() as run:
        comp = run.components["teams"]
        team, channel = comp.vendor_id("team", "Support"), comp.vendor_id("channel", "Support/refunds")
        run.call("teams_send_channel_message", {"team_id": team, "channel_id": channel, "content": "refund?"})
        waited = run.call("world_wait", {"minutes": 2})
        assert any("Priya posted in teams #Support/refunds: On it." in n for n in waited["notifications"])
        listed = run.call("teams_list_channel_messages", {"team_id": team, "channel_id": channel})["value"]
        assert [m["body"]["content"] for m in listed] == ["refund?", "On it."]


# -- Salesforce --------------------------------------------------------------------------------------------------


def _check_id(value, obj):
    assert is_salesforce_id(value) and value.startswith(KEY_PREFIX[obj]), (value, obj)


def test_salesforce_ids_and_records():
    f = salesforce_compatible()
    with env(f).run(seed=11) as run:
        q = run.call("salesforce_query", {"query": "SELECT Id, Name, AccountId, Amount, OwnerId, CloseDate "
                                                   "FROM Opportunity ORDER BY Amount DESC"})
        assert q["totalSize"] == 2 and q["done"] is True
        opp = q["records"][0]
        _check_id(opp["Id"], "Opportunity")
        _check_id(opp["AccountId"], "Account")
        _check_id(opp["OwnerId"], "User")
        assert opp["attributes"] == {"type": "Opportunity",
                                     "url": f"/services/data/v60.0/sobjects/Opportunity/{opp['Id']}"}
        assert opp["Amount"] == 48000 and opp["Name"] == "Acme renewal" and opp["CloseDate"] == "2026-02-27"
        acct = opp["AccountId"]
        # field names come back in Salesforce's case whatever case the query used
        lower = run.call("salesforce_query", {"query": "select id, name from account where industry = 'Technology'"})
        assert list(lower["records"][0]) == ["attributes", "Id", "Name"]

        # an id handed out is accepted back: 18 characters, 15 characters, any case, in queries and WHERE clauses
        for form in (acct, acct[:15], acct.lower()):
            got = run.call("salesforce_get_record", {"objectName": "Account", "recordId": form})
            assert got["Id"] == acct and got["Name"] == "Acme Corp"
        assert got["AnnualRevenue"] == 5000000 and got["CreatedById"] is None and got["attributes"]["type"] == "Account"
        assert "object" not in got and "owner_id" not in got and got["OwnerId"] == opp["OwnerId"]
        contacts = run.call("salesforce_query", {"query": f"SELECT Id, LastName FROM Contact WHERE AccountId = '{acct[:15]}'"})
        assert [r["LastName"] for r in contacts["records"]] == ["Whitfield"]
        count = run.call("salesforce_query", {"query": f"SELECT COUNT() FROM Contact WHERE AccountId = '{acct}'"})
        assert count == {"totalSize": 1, "done": True, "records": []}
        rows = run.call("salesforce_query_records", {"objectName": "Contact", "fields": ["email", "AccountId"],
                                                     "whereClause": f"AccountId = '{acct.upper()}'"})
        assert rows["totalSize"] == 1 and list(rows["records"][0]) == ["attributes", "Id", "Email", "AccountId"]
        _check_id(rows["records"][0]["Id"], "Contact")
        some = run.call("salesforce_get_record", {"objectName": "Account", "recordId": acct, "fields": ["Name"]})
        assert some == {"attributes": got["attributes"], "Id": acct, "Name": "Acme Corp"}

        found = run.call("salesforce_search_all", {"searchTerm": "acme"})["searchRecords"]
        assert [(r["attributes"]["type"], r["Id"]) for r in found][:1] == [("Account", acct)]
        assert found[0]["Name"] == "Acme Corp"
        case = run.call("salesforce_search_all", {"searchTerm": "invoice", "objects": ["Case"]})["searchRecords"][0]
        assert case["Subject"] == "Invoice shows the wrong amount"
        _check_id(case["Id"], "Case")

        # the engine still holds its own ids
        assert run["salesforce"].accounts.values("id") == ["acct_1", "acct_2"]
        assert run.components["salesforce"].engine_id(acct) == "acct_1"
        assert run.call("salesforce_get_record", {"objectName": "Account", "recordId": "acct_1"})["Id"] == acct


def test_salesforce_writes():
    marco = Human("Marco Rossi", handle="marco")
    with env(salesforce_compatible(), humans=[marco]).run() as run:
        created = run.call("salesforce_create_record", {"objectName": "Lead",
                                                        "data": {"LastName": "Lee", "Company": "Hooli"}})
        assert created["success"] is True and created["errors"] == []
        lead = created["id"]
        _check_id(lead, "Lead")
        assert run.call("salesforce_update_record", {"objectName": "Lead", "recordId": lead[:15],
                                                     "data": {"OwnerId": "marco"}}) == created
        got = run.call("salesforce_get_record", {"objectName": "Lead", "recordId": lead})
        marco_id = got["OwnerId"]
        _check_id(marco_id, "User")
        assert got["CreatedById"] != marco_id and got["LastModifiedById"] == got["CreatedById"]
        # a user id handed out is accepted back as an owner
        run.call("salesforce_update_record", {"objectName": "Lead", "recordId": lead, "data": {"OwnerId": got["CreatedById"]}})
        assert run["salesforce"].leads.where(last_name="Lee").first().owner_id == "agent"
        run.call("salesforce_update_record", {"objectName": "Lead", "recordId": lead, "data": {"OwnerId": marco_id}})
        assert run["salesforce"].leads.where(last_name="Lee").first().owner_id == "marco"

        acct = run.call("salesforce_query", {"query": "SELECT Id FROM Account WHERE Name = 'Acme Corp'"})["records"][0]["Id"]
        conv = run.call("salesforce_convert_lead", {"leadId": lead, "accountId": acct})
        assert conv["leadId"] == lead and conv["accountId"] == acct and conv["success"] is True
        _check_id(conv["contactId"], "Contact")
        _check_id(conv["opportunityId"], "Opportunity")
        no_opp = run.call("salesforce_create_record", {"objectName": "Lead", "data": {"LastName": "Kim", "Company": "K"}})
        assert run.call("salesforce_convert_lead", {"leadId": no_opp["id"], "createOpportunity": False})[
            "opportunityId"] is None

        gone = run.call("salesforce_delete_record", {"objectName": "Account", "recordId": acct})
        assert gone == {"id": acct, "success": True, "errors": []}
        r = run.handle("salesforce_get_record", {"objectName": "Account", "recordId": acct})
        assert json.loads(r.content) == [{"message": f"No account with id '{acct}'", "errorCode": "NOT_FOUND",
                                          "fields": []}]
        assert run["salesforce"].deletions.count() >= 4


@pytest.mark.parametrize("tool, args, code", [
    ("salesforce_query", {"query": "SELECT Foo FROM Account"}, "INVALID_FIELD"),
    ("salesforce_query", {"query": "SELECT Id FROM Account; DELETE"}, "MALFORMED_QUERY"),
    ("salesforce_query", {"query": "SELECT Id FROM Widget"}, "INVALID_TYPE"),
    ("salesforce_create_record", {"objectName": "Lead", "data": {"LastName": "x"}}, "REQUIRED_FIELD_MISSING"),
    ("salesforce_create_record", {"objectName": "Lead", "data": {"LastName": "x", "Company": "y", "IsConverted": True}},
     "INVALID_FIELD_FOR_INSERT_UPDATE"),
    ("salesforce_create_record", {"objectName": "Contact", "data": {"LastName": "x", "AccountId": "001000000000000AAA"}},
     "INVALID_CROSS_REFERENCE_KEY"),
    ("salesforce_update_record", {"objectName": "Case", "recordId": "case_1", "data": {"Status": "Bogus"}},
     "FIELD_INTEGRITY_EXCEPTION"),
    ("salesforce_update_record", {"objectName": "Case", "recordId": "case_1", "data": {"OwnerId": "ghost"}},
     "INVALID_CROSS_REFERENCE_KEY"),
    ("salesforce_update_record", {"objectName": "Case", "recordId": "case_1", "data": {}}, "NO_CHANGES"),
    ("salesforce_search_all", {"searchTerm": "a"}, "SEARCH_TOO_SHORT"),
    ("salesforce_get_record", {"recordId": "x"}, "INVALID_FIELD"),
])
def test_salesforce_errors(tool, args, code):
    with env(salesforce_compatible(), humans=[Human("Marco", handle="marco")]).run() as run:
        r = run.handle(tool, args)
        body = json.loads(r.content)
        assert r.is_error and isinstance(body, list) and body[0]["errorCode"] == code and body[0]["fields"] == []


def test_salesforce_converted_lead_error():
    with env(salesforce_compatible()).run() as run:
        run.call("salesforce_convert_lead", {"leadId": "lead_1"})
        with pytest.raises(ToolError) as e:
            run.call("salesforce_convert_lead", {"leadId": "lead_1"})
        assert e.value.code == "CANNOT_UPDATE_CONVERTED_LEAD" and e.value.engine_code == "already_converted"


def test_salesforce_describe():
    with env(salesforce_compatible()).run() as run:
        objs = run.call("salesforce_search_objects", {"searchPattern": "opp"})["sobjects"]
        assert objs == [{"name": "Opportunity", "label": "Opportunity", "labelPlural": "Opportunities",
                         "keyPrefix": "006", "custom": False, "queryable": True, "searchable": True,
                         "createable": True, "updateable": True, "deletable": True}]
        everything = run.call("salesforce_search_objects", {"searchPattern": ""})
        assert {o["name"]: o["keyPrefix"] for o in everything["sobjects"]} == {
            k: v for k, v in KEY_PREFIX.items() if k != "User"}
        assert everything["encoding"] == "UTF-8"
        d = run.call("salesforce_describe_object", {"objectName": "Opportunity"})
        assert d["name"] == "Opportunity" and d["keyPrefix"] == "006" and d["labelPlural"] == "Opportunities"
        fields = {f["name"]: f for f in d["fields"]}
        assert fields["Id"]["type"] == "id" and fields["Id"]["nillable"] is False and fields["Id"]["label"] == "Record ID"
        assert fields["AccountId"]["type"] == "reference" and fields["AccountId"]["referenceTo"] == ["Account"]
        assert fields["AccountId"]["label"] == "Account ID"
        assert fields["OwnerId"]["referenceTo"] == ["User"] and fields["CreatedById"]["type"] == "reference"
        assert fields["StageName"]["type"] == "picklist" and fields["StageName"]["nillable"] is False
        assert {"value": "Closed Won", "label": "Closed Won", "active": True, "defaultValue": False} in (
            fields["StageName"]["picklistValues"])
        assert fields["Amount"]["type"] == "double" and fields["IsWon"]["createable"] is False
        # the names describe returns work in queries
        q = run.call("salesforce_query", {"query": "SELECT CreatedById, LastModifiedById FROM Opportunity LIMIT 1"})
        assert list(q["records"][0]) == ["attributes", "CreatedById", "LastModifiedById"]


def test_salesforce_added_tools_get_ids_mapped():
    schema = json.loads(sf_module.SCHEMA.read_text())
    schema["tools"].append({"name": "salesforce_add_note", "description": "Add a note to a record.",
                            "inputSchema": {"type": "object", "properties": {"recordId": {"type": "string"},
                                                                             "body": {"type": "string"}},
                                            "required": ["recordId", "body"]}})
    f = salesforce_compatible(schema=schema, map={"add_note": ("add_note", {"recordId": "record_id"}),
                                                  "query": ("query", {"query": "soql"})}, hide=["search_all"])
    assert "query" not in f.shape.results and "search_all" not in f.shape.results  # overridden or hidden
    with env(f).run() as run:
        opp = run.components["salesforce"].vendor_id("record", "opp_1")
        note = run.call("salesforce_add_note", {"recordId": opp, "body": "Sent the quote."})
        assert note["parent_id"] == opp and note["object"] == "Note"
        _check_id(note["id"], "Note")
        _check_id(note["owner_id"], "User")
        assert run["salesforce"].notes.first().parent_id == "opp_1"
        assert run.call("salesforce_query", {"query": "SELECT Id FROM Account LIMIT 1"})["total_size"] == 1


def test_salesforce_config_options_and_custom_ids():
    cfg = {"components": {"salesforce": {"component": "agentfixture.flavours.salesforce:salesforce_compatible",
                                         "options": {"sample": False, "accounts": [{"id": "001A", "name": "Wayne"}]}}}}
    with Env.from_config(cfg).run() as run:
        rec = run.call("salesforce_query", {"query": "SELECT Id, Name FROM Account"})["records"][0]
        _check_id(rec["Id"], "Account")  # a custom engine id still gets the right key prefix
    cfg["components"]["salesforce"]["options"]["vendor_shapes"] = False
    with Env.from_config(cfg).run() as run:
        assert run.call("salesforce_query", {"query": "SELECT Id FROM Account"})["records"][0]["Id"] == "001A"


def test_sf_field_names():
    assert [sf_field(f) for f in ("id", "stage_name", "created_by", "last_modified_by", "account_id")] == [
        "Id", "StageName", "CreatedById", "LastModifiedById", "AccountId"]


def test_salesforce_ids_for_deleted_and_unknown_records():
    with env(salesforce_compatible()).run() as run:
        comp = run.components["salesforce"]
        run.call("salesforce_delete_record", {"objectName": "Case", "recordId": "case_1"})  # an engine id
        _check_id(comp.vendor_id("record", "case_1"), "Case")  # the deletions table still knows its object
        assert comp.vendor_id("record", "nothing_9").startswith("000")
