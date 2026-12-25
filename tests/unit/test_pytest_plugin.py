"""The pytest plugin: auto-discovered config, the run and agentfixture_env fixtures, markers, reports and saving."""

import json
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

CONFIG = {"name": "shop", "components": {"payments": {"component": "payments", "options": {
    "charges": [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]}}}}
SCENARIO = {"name": "refund", "seed": 7, "components": {"payments": {
    "charges": [{"id": "ch_9", "customer": "cus_9", "amount": "10.00"}]}}}


def _loaded_by_entry_point() -> bool:
    return any(ep.name == "agentfixture" for ep in entry_points(group="pytest11"))


def _pytest(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    # Installed packages load the plugin through the entry point; a bare checkout needs -p.
    extra = () if _loaded_by_entry_point() else ("-p", "agentfixture.pytest_plugin")
    return pytester.runpytest(*extra, "-p", "no:cacheprovider", *args)


def test_entry_point_is_declared():
    text = (Path(__file__).parents[2] / "pyproject.toml").read_text()
    assert '[project.entry-points.pytest11]\nagentfixture = "agentfixture.pytest_plugin"' in text


def test_run_fixture_from_rootdir_config(pytester):
    pytester.makefile(".json", agentfixture=json.dumps(CONFIG))
    pytester.makepyfile(test_afp_one="""
        from agentfixture import Env

        def test_run(run, agentfixture_env):
            assert isinstance(agentfixture_env, Env) and agentfixture_env.name == "shop"
            assert run._started and run.seed == 0
            assert '"amount": "900.00"' in run.handle("payments_get_charge", {"charge_id": "ch_1"}).content

        def test_same_env_object_is_reused(agentfixture_env, request):
            assert request.getfixturevalue("agentfixture_env") is agentfixture_env
    """)
    _pytest(pytester).assert_outcomes(passed=2)


def test_failure_attaches_report_and_save_writes_runs(pytester, tmp_path):
    pytester.makefile(".json", agentfixture=json.dumps(CONFIG))
    pytester.makepyfile(test_afp_fail="""
        def test_bad_refund(run):
            run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 5})
            run.check(False, "no refunds without approval")
            assert False, "agent misbehaved"

        def test_fine(run):
            pass
    """)
    out = tmp_path / "runs"
    res = _pytest(pytester, f"--agentfixture-save={out}")
    res.assert_outcomes(passed=1, failed=1)
    res.stdout.fnmatch_lines(["*agentfixture report*", "*no refunds without approval*"])
    files = sorted(p.name for p in out.iterdir())
    assert files == ["test_afp_fail.py_test_bad_refund.jsonl", "test_afp_fail.py_test_fine.jsonl"]
    lines = [json.loads(x) for x in (out / files[0]).read_text().splitlines()]
    assert lines[0]["type"] == "run" and any(x.get("op") == "create_refund" for x in lines)


def test_passing_tests_get_no_report(pytester):
    pytester.makefile(".json", agentfixture=json.dumps(CONFIG))
    pytester.makepyfile(test_afp_ok="def test_ok(run):\n    run.check(False, 'not reported')\n")
    res = _pytest(pytester, "-rA")
    res.assert_outcomes(passed=1)
    assert "agentfixture report" not in res.stdout.str()


def test_cli_config_profile_and_seed(pytester, monkeypatch):
    cfg = dict(CONFIG, profiles={"test": {"default": "sim"}, "ci": {"default": "sim"}})
    sub = pytester.mkdir("conf")
    (sub / "world.json").write_text(json.dumps(cfg))
    pytester.makepyfile(test_afp_cli="""
        def test_settings(run):
            assert run.seed == 42
            assert run.env.source == {"config": run.env.source["config"], "profile": "ci"}
            assert run.env.source["config"].endswith("world.json")
    """)
    monkeypatch.delenv("AGENTFIXTURE_PROFILE", raising=False)
    _pytest(pytester, "--agentfixture-config=conf/world.json", "--agentfixture-profile=ci",
            "--agentfixture-seed=42").assert_outcomes(passed=1)


def test_ini_options_and_env_var_profile(pytester, monkeypatch):
    cfg = dict(CONFIG, profiles={"test": {"default": "sim"}, "staging": {"default": "sim"},
                                 "nightly": {"default": "sim"}})
    (pytester.mkdir("cfg") / "af.json").write_text(json.dumps(cfg))
    pytester.makeini("[pytest]\nagentfixture_config = cfg/af.json\nagentfixture_profile = staging\n")
    pytester.makepyfile(test_afp_ini="""
        import os

        def test_profile(run):
            assert run.env.source["profile"] == os.environ.get("EXPECT", "staging")
    """)
    monkeypatch.delenv("AGENTFIXTURE_PROFILE", raising=False)
    _pytest(pytester).assert_outcomes(passed=1)
    monkeypatch.setenv("AGENTFIXTURE_PROFILE", "nightly")  # the environment beats the ini option
    monkeypatch.setenv("EXPECT", "nightly")
    _pytest(pytester).assert_outcomes(passed=1)


def test_markers_override_and_scenarios(pytester):
    pytester.makefile(".json", agentfixture=json.dumps(CONFIG))
    other = dict(CONFIG, name="other", profiles={"test": {"default": "sim"}, "alt": {"default": "sim"}})
    (pytester.path / "other.json").write_text(json.dumps(other))
    (pytester.mkdir("scenarios") / "refund.json").write_text(json.dumps(SCENARIO))
    pytester.makepyfile(test_afp_marks="""
        import pytest

        pytestmark = pytest.mark.agentfixture(seed=3)

        def test_module_seed(run):
            assert run.seed == 3

        @pytest.mark.agentfixture(seed=5, config="other.json", profile="alt")
        def test_closest_marker_wins(run):
            assert run.seed == 5 and run.env.name == "other" and run.env.source["profile"] == "alt"

        @pytest.mark.agentfixture(scenario="scenarios/refund.json", seed=None)
        def test_scenario_uses_its_seed(run):
            assert run.seed == 7 and "payments" in run.components
            assert run.handle("payments_get_charge", {"charge_id": "ch_9"}).is_error is False

        @pytest.mark.agentfixture("positional")
        def test_bad_marker(run):
            pass

        @pytest.mark.agentfixture(colour="red")
        def test_unknown_key(run):
            pass
    """)
    res = _pytest(pytester)
    res.assert_outcomes(passed=3, errors=2)
    res.stdout.fnmatch_lines(["*takes keyword arguments config, profile, seed, scenario*"])


def test_missing_config_is_a_clear_error_and_unrelated_tests_pass(pytester):
    pytester.makepyfile(test_afp_none="""
        def test_unrelated():
            assert True

        def test_needs_world(run):
            pass
    """)
    res = _pytest(pytester)
    res.assert_outcomes(passed=1, errors=1)
    res.stdout.fnmatch_lines(["*needs an environment: add agentfixture.yaml*"])


def test_yaml_config_and_marker_config_next_to_the_test(pytester):
    pytest.importorskip("yaml")
    pytester.makefile(".yaml", agentfixture="name: yamlshop\ncomponents:\n  payments: payments\n")
    tests = pytester.mkdir("tests")
    (tests / "local.json").write_text(json.dumps(dict(CONFIG, name="local")))
    (tests / "test_afp_y.py").write_text(
        "import pytest\n\n"
        "def test_root(run):\n    assert run.env.name == 'yamlshop'\n\n"
        "@pytest.mark.agentfixture(config='local.json')\n"
        "def test_local(run):\n    assert run.env.name == 'local'\n"
    )
    _pytest(pytester).assert_outcomes(passed=2)


def test_absolute_and_missing_config_paths(pytester):
    absolute = pytester.path / "abs.json"
    absolute.write_text(json.dumps(dict(CONFIG, name="absolute")))
    pytester.makepyfile(test_afp_paths=f"""
        import pytest

        @pytest.mark.agentfixture(config={str(absolute)!r})
        def test_absolute(run):
            assert run.env.name == "absolute"

        @pytest.mark.agentfixture(config="nowhere/none.json")
        def test_missing(run):
            pass
    """)
    res = _pytest(pytester)
    res.assert_outcomes(passed=1, errors=1)
    res.stdout.fnmatch_lines(["*No config file at*none.json*"])


def test_user_fixture_named_run_wins(pytester):
    pytester.makeconftest("import pytest\n\n@pytest.fixture\ndef run():\n    return 'mine'\n")
    pytester.makepyfile(test_afp_mine="def test_mine(run):\n    assert run == 'mine'\n")
    _pytest(pytester).assert_outcomes(passed=1)


def test_markers_are_registered(pytester):
    res = _pytest(pytester, "--markers")
    res.stdout.fnmatch_lines(["*@pytest.mark.agentfixture(config=None, profile=None, seed=None, scenario=None)*"])
    help_ = _pytest(pytester, "--help")
    help_.stdout.fnmatch_lines(["*--agentfixture-config*", "*--agentfixture-save*"])


def test_plugin_import_is_cheap():
    # Loading the plugin must not import the environment, the scenario engine or any agent framework.
    code = ("import sys, agentfixture.pytest_plugin; "
            "heavy = [m for m in ('agentfixture.scenario', 'agentfixture.profiles', 'agentfixture.integrations', "
            "'yaml', 'mcp', 'crewai', 'autogen_core', 'agno', 'strands', 'ag2') if m in sys.modules]; "
            "print(heavy)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"
