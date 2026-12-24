"""Tool parity: diffing a component's tools against a captured tools/list."""

import copy
import json

import pytest

from agentfixture.cli import main
from agentfixture.components import Chat
from agentfixture.flavours import slack_compatible
from agentfixture.flavours.slack import SCHEMA
from agentfixture.parity import assert_parity, compare, diff_schema, parity
from agentfixture.sdk import ToolSpec

TARGET = "agentfixture.flavours.slack:slack_compatible"


def schema():
    return json.loads(SCHEMA.read_text())


def drifted():
    """The vendor changed a description, an argument, a type, added a tool and removed one."""
    s = schema()
    tools = {t["name"]: t for t in s["tools"]}
    tools["slack_list_channels"]["description"] += " Archived channels are left out."
    post = tools["slack_post_message"]["inputSchema"]
    post["properties"]["thread_ts"] = {"type": "string"}
    post["required"].append("thread_ts")
    tools["slack_get_channel_history"]["inputSchema"]["properties"]["limit"]["type"] = "number"
    del tools["slack_get_users"]
    s["tools"] = list(tools.values()) + [{"name": "slack_add_reaction", "description": "Add an emoji reaction.",
                                          "inputSchema": {"type": "object", "properties": {}}}]
    return s


def test_shipped_slack_flavour_matches_its_schema():
    report = assert_parity(slack_compatible(), SCHEMA, exposed=True)
    assert report.ok and len(report.matched) == 5 and not report.hints
    assert "OK (5 of 5 reference tools match)" in str(report)


def test_drift_is_reported():
    report = parity(slack_compatible(), drifted(), exposed=True)
    assert not report.ok
    assert report.missing == ["slack_add_reaction"]
    assert report.extra == ["slack_get_users"]
    assert set(report.changed) == {"slack_list_channels", "slack_post_message", "slack_get_channel_history"}
    assert report.changed["slack_list_channels"][0].startswith("description differs")
    assert report.changed["slack_post_message"] == ["input.thread_ts: missing (the reference has this argument)"]
    assert report.changed["slack_get_channel_history"] == [
        "input.limit: type is integer here, number in the reference"]
    text = str(report)
    for bit in ("DRIFT", "missing (in the reference, not here)", "- slack_add_reaction", "+ slack_get_users",
                "~ slack_post_message"):
        assert bit in text
    d = report.to_dict()
    assert d["ok"] is False and d["missing"] == ["slack_add_reaction"] and json.dumps(d)
    with pytest.raises(AssertionError, match="slack_add_reaction"):
        assert_parity(slack_compatible(), drifted(), exposed=True)


def test_names_without_the_prefix_get_a_hint():
    report = parity(slack_compatible(), SCHEMA)
    assert not report.ok and "exposed=True" in report.hints[0]
    assert "hint:" in str(report)


def test_compare_plain_lists_and_labels():
    a = [ToolSpec("x", "Does x.", {"type": "object", "properties": {}})]
    b = {"tools": [{"name": "x", "description": "Does x.", "inputSchema": {"type": "object", "properties": {}}}]}
    r = compare(a, b)
    assert r.ok and r.component == "reference" and r.reference == "reference"
    r = compare(Chat(), b, reference_name="live")
    assert r.component == "chat" and r.reference == "live" and r.missing == ["x"] and "post_message" in r.extra


def test_diff_schema_details():
    base = {
        "type": "object",
        "description": "Arguments.",
        "$defs": {"Mode": {"type": "string", "enum": ["a", "b"]}},
        "properties": {
            "mode": {"$ref": "#/$defs/Mode"},
            "maybe": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "tags": {"type": "array", "items": {"type": "string"}},
            "multi": {"type": ["string", "integer"]},
            "ext": {"$ref": "https://example.test/schema.json"},
            "nested": {"type": "object", "properties": {"deep": {"type": "integer", "description": "Deep."}}},
        },
        "required": ["mode"],
    }
    assert diff_schema(base, copy.deepcopy(base)) == []
    other = copy.deepcopy(base)
    other["description"] = "Changed."
    other["$defs"]["Mode"]["enum"] = ["a", "c"]
    other["properties"]["maybe"] = {"type": "string"}
    other["properties"]["tags"]["items"]["type"] = "integer"
    other["properties"]["multi"]["type"] = ["string"]
    other["properties"]["nested"]["properties"]["deep"]["description"] = "Deeper."
    other["required"] = ["maybe"]
    problems = diff_schema(base, other)
    assert "input: description differs: here \"Arguments.\", reference \"Changed.\"" in problems
    assert "input.mode: allowed values are ['a', 'b'] here, ['a', 'c'] in the reference" in problems
    assert "input.maybe: type is null | string here, string in the reference" in problems
    assert "input.tags[]: type is string here, integer in the reference" in problems
    assert "input.multi: type is integer | string here, string in the reference" in problems
    assert "input.nested.deep: description differs: here \"Deep.\", reference \"Deeper.\"" in problems
    assert "input.maybe: required in the reference, optional here" in problems
    assert "input.mode: required here, optional in the reference" in problems
    # long descriptions are shortened in the report, and odd nodes are skipped rather than crashing
    long = diff_schema({"type": "object", "description": "x" * 300}, {"type": "object"})
    assert "..." in long[0] and "(none)" in long[0]
    assert diff_schema({"type": "object", "properties": {"a": True}}, {"type": "object", "properties": {"a": {}}}) == []
    assert diff_schema({"properties": {"a": {}}}, {}) == ["input.a: extra (not in the reference)"]
    assert diff_schema({"anyOf": [True, {"type": "string"}]}, {"type": "string"}) == []
    assert diff_schema({"description": ["odd"]}, {})[0].startswith('input: description differs: here "[\\"odd\\"]"')


# -- the command line, against a saved file -----------------------------------------------------------


def test_parity_cli_ok_and_drift(capsys, tmp_path):
    assert main(["parity", TARGET, "--against", str(SCHEMA), "--exposed"]) == 0
    assert "OK" in capsys.readouterr().out
    bad = tmp_path / "drifted.json"
    bad.write_text(json.dumps(drifted()))
    assert main(["parity", TARGET, "--against", str(bad), "--exposed"]) == 1
    assert "DRIFT" in capsys.readouterr().out
    assert main(["parity", TARGET, "--against", str(bad), "--exposed", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["missing"] == ["slack_add_reaction"]


def test_parity_cli_targets(capsys, tmp_path, monkeypatch):
    # an installed component by name, and module:attr pointing at an instance
    assert main(["parity", "chat", "--against", str(SCHEMA)]) == 1
    (tmp_path / "myflavours.py").write_text(
        "from agentfixture.flavours import slack_compatible\nslack = slack_compatible()\nnot_a_component = 3\n")
    monkeypatch.chdir(tmp_path)
    assert main(["parity", "myflavours:slack", "--against", str(SCHEMA), "--exposed"]) == 0
    capsys.readouterr()
    with pytest.raises(SystemExit, match="not an agentfixture component"):
        main(["parity", "myflavours:not_a_component", "--against", str(SCHEMA)])
    with pytest.raises(SystemExit, match="module:attribute"):
        main(["parity", "no-such-component", "--against", str(SCHEMA)])
    # a missing or broken reference file
    assert main(["parity", TARGET, "--against", str(tmp_path / "missing.json")]) == 2
    (tmp_path / "broken.json").write_text("{")
    assert main(["parity", TARGET, "--against", str(tmp_path / "broken.json")]) == 2
    assert "can't read the reference" in capsys.readouterr().err
