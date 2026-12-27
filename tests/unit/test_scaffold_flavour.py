"""``agentfixture new flavour``: the generated package imports, builds, and its own tests pass."""

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentfixture.cli import main
from agentfixture.flavours import salesforce as sf_module
from agentfixture.flavours import slack as slack_module
from agentfixture.flavours import teams as teams_module
from agentfixture.parity import parity
from agentfixture.scaffold import ENGINES, new_flavour
from agentfixture.sdk import Flavour
from agentfixture.testkit import conformance


def _load(root: Path, name: str, monkeypatch):
    monkeypatch.syspath_prepend(str(root / "src"))
    module = f"agentfixture_{name}"
    sys.modules.pop(module, None)
    return importlib.import_module(module)


def _run_generated_tests(root: Path) -> None:
    src = str(Path(__file__).resolve().parents[2] / "src")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(root / "tests")],
                       env={"PYTHONPATH": f"{root / 'src'}:{src}", "PATH": ""}, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_every_engine_gives_a_working_flavour(engine, tmp_path, monkeypatch):
    name = f"vendor_{engine}"
    root = new_flavour(name, tmp_path, engine=engine)
    assert root.name == f"agentfixture-vendor-{engine}"
    mod = _load(root, name, monkeypatch)
    f = getattr(mod, f"{name}_compatible")()
    assert isinstance(f, Flavour) and f.name == name and f.shape is mod.SHAPE
    assert mod.PREFIX == f"{name}_" and mod.MAP == {} and mod.HIDE == []
    assert parity(f, mod.SCHEMA, exposed=True).ok
    assert conformance(f).ok
    assert getattr(mod, f"{name}_compatible")(vendor_shapes=False).shape is None
    pyproject = (root / "pyproject.toml").read_text()
    assert f'{name} = "agentfixture_{name}:{name}_compatible"' in pyproject
    assert "not affiliated with or endorsed by" in (root / "README.md").read_text().lower()


@pytest.mark.parametrize("module, engine", [(slack_module, "chat"), (teams_module, "teams"), (sf_module, "crm")])
def test_from_a_captured_schema(module, engine, tmp_path, monkeypatch):
    vendor = module.SCHEMA.stem.split(".")[0]  # slack, teams, salesforce: the tools start with "<vendor>_"
    root = new_flavour(vendor, tmp_path, engine=engine, from_mcp=module.SCHEMA)
    mod = _load(root, vendor, monkeypatch)
    assert mod.PREFIX == f"{vendor}_"
    assert json.loads(mod.SCHEMA.read_text()) == json.loads(module.SCHEMA.read_text())
    f = getattr(mod, f"{vendor}_compatible")()
    report = parity(f, mod.SCHEMA, exposed=True)
    assert not report.extra and not report.changed
    assert sorted(report.missing) == sorted(f"{vendor}_{t}" for t in mod.HIDE)
    assert conformance(f).ok
    text = (root / f"src/agentfixture_{vendor}/__init__.py").read_text()
    assert "TODO: check the guess" in text


def test_the_slack_guesses_match_the_built_in_flavour(tmp_path, monkeypatch):
    root = new_flavour("slack", tmp_path, engine="chat", from_mcp=slack_module.SCHEMA)
    mod = _load(root, "slack", monkeypatch)
    assert mod.HIDE == []
    assert mod.MAP == {
        "post_message": ("post_message", {"channel_id": "channel", "unfurl_links": None}),
        "get_channel_history": ("read_channel", {"channel_id": "channel"}),
        "send_direct_message": ("send_dm", {"user_id": "to"}),
        "get_users": "list_people",
    }


def test_generated_tests_pass(tmp_path):
    root = new_flavour("hubspot", tmp_path, engine="crm")
    _run_generated_tests(root)
    captured = new_flavour("teams", tmp_path / "x", engine="teams", from_mcp=teams_module.SCHEMA)
    _run_generated_tests(captured)  # some tools are left in HIDE; the generated parity test allows for them


def test_unprefixed_and_unusable_vendor_tools(tmp_path, monkeypatch):
    schema = {"tools": [
        {"name": "chat.postMessage", "description": "Post a message.", "inputSchema": {"type": "object"}},
        {"name": "list_people", "description": "List the people.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "read_channel", "description": "Read a channel.",
         "inputSchema": {"type": "object", "properties": {"channel": {"type": "string"}, "count": {"type": "integer"}},
                         "required": ["channel"]}},
        {"name": "frobnicate_widgets", "description": "Frobnicate.",
         "inputSchema": {"type": "object", "properties": {"widget": {"type": "string"}}, "required": ["widget"]}},
    ]}
    path = tmp_path / "tools.json"
    path.write_text(json.dumps(schema))
    root = new_flavour("acme", tmp_path, engine="chat", from_mcp=path)
    mod = _load(root, "acme", monkeypatch)
    assert mod.PREFIX is None
    assert mod.MAP == {"read_channel": ("read_channel", {"count": None})}  # an optional argument nobody matched
    assert list(mod.HIDE) == ["chat.postMessage", "frobnicate_widgets"]
    text = (root / "src/agentfixture_acme/__init__.py").read_text()
    assert "the name isn't valid for model APIs" in text and "TODO: no engine tool matches" in text
    assert "ignored: count" in text
    f = mod.acme_compatible()
    report = parity(f, mod.SCHEMA)
    assert not report.extra and not report.changed and sorted(report.missing) == sorted(mod.HIDE)
    _run_generated_tests(root)


def test_custom_engine_by_module_and_class(tmp_path, monkeypatch):
    root = new_flavour("ledgerish", tmp_path, engine="agentfixture.components.bank:Bank")
    mod = _load(root, "ledgerish", monkeypatch)
    assert type(mod.ledgerish_compatible().engine).__name__ == "Bank"


@pytest.mark.parametrize("kwargs, match", [
    (dict(name="1bad"), "Name must start with a letter"),
    (dict(name="okname", engine="nope"), "Unknown engine 'nope'"),
    (dict(name="okname", engine="agentfixture.components:Nope"), "Can't load engine"),
    (dict(name="okname", engine="no_such_module_xyz:Thing"), "Can't load engine"),
])
def test_scaffold_mistakes(kwargs, match, tmp_path):
    with pytest.raises(ValueError, match=match):
        new_flavour(where=tmp_path, **kwargs)


def test_cli(tmp_path, capsys):
    assert main(["new", "flavour", "zendesk-ish", "--engine", "email", "--dir", str(tmp_path)]) == 0
    assert "Created" in capsys.readouterr().out
    assert (tmp_path / "agentfixture-zendesk-ish" / "src" / "agentfixture_zendesk_ish" / "zendesk_ish.tools.json").exists()
    assert main(["new", "flavour", "zendesk-ish", "--dir", str(tmp_path)]) == 2
    assert "already exists" in capsys.readouterr().err
    assert main(["new", "flavour", "x2", "--engine", "nope", "--dir", str(tmp_path)]) == 2
    assert main(["new", "flavour", "x3", "--from-mcp", str(tmp_path / "missing.json"), "--dir", str(tmp_path)]) == 2
    assert main(["new", "component", "x4", "--engine", "crm", "--dir", str(tmp_path)]) == 2
    assert "--engine and --from-mcp are for" in capsys.readouterr().err
    path = tmp_path / "s.json"
    path.write_text(slack_module.SCHEMA.read_text())
    assert main(["new", "flavour", "slack", "--from-mcp", str(path), "--dir", str(tmp_path / "y")]) == 0
