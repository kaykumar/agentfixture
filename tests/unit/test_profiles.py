"""Config files and profiles: loading, validation, modes per profile, settings, and how agents connect."""

import json
import sys
import textwrap

import pytest

from agentfixture import Env, cli
from agentfixture.components import Payments
from agentfixture.guard import ProductionCredentialsError
from agentfixture.policy import Policy
from agentfixture.profiles import (
    ConfigError,
    build_env,
    builder_from_config,
    describe_profiles,
    load_config,
    mcp_config,
    mcp_servers,
    only,
    resolve_modes,
    selected_profile,
)
from agentfixture.remote import Remote

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]

CONFIG = {
    "name": "support",
    "components": {
        "teams": "teams",
        "email": {"component": "email", "options": {"address": "support@acme.test"}},
        "payments": {
            "component": "payments",
            "options": {"charges": CHARGES},
            "sandbox": {"command": ["vendor-mcp", "--test"], "env": {"VENDOR_KEY": "${VENDOR_TEST_KEY}"}},
            "real": {"command": "vendor-mcp --live", "env": {"VENDOR_KEY": "${VENDOR_LIVE_KEY}"},
                     "tools": {"create_refund": {"risk": "money"}}},
        },
        "crm": {"component": "sql", "remote": {"url": "https://crm.example.test/mcp",
                                               "headers": {"Authorization": "Bearer ${CRM_TOKEN}"}}},
    },
    "egress": ["api.anthropic.com"],
    "profiles": {
        "test": {"default": "sim"},
        "staging": {"default": "sandbox", "teams": "sim", "email": "sim", "credentials": "error"},
        "prod": {"default": "real", "teams": "sim", "email": "sim", "egress": True,
                 "credentials": {"mode": "error", "allow": ["SOME_VAR"]}, "tick": 1,
                 "policy": {"read_only": ["crm"], "require_approval": [{"risk": "money", "over": 100}]}},
    },
}


@pytest.fixture(autouse=True)
def _no_profile_env(monkeypatch):
    monkeypatch.delenv("AGENTFIXTURE_PROFILE", raising=False)


def test_test_profile_is_all_virtual():
    env = Env.from_config(CONFIG)
    assert env.name == "support"
    assert [c.name for c in env.components] == ["teams", "email", "payments", "crm"]
    assert all(c.mode == "sim" and not isinstance(c, Remote) for c in env.components)
    assert env.egress_allow == ["api.anthropic.com"]
    assert env.source == {"config": None, "profile": "test"}
    assert env.policy is None
    with env.run() as run:
        assert run.call("payments_get_charge", {"charge_id": "ch_1"})["amount"] == "900.00"
        assert run.components["email"].address == "support@acme.test"


def test_profile_from_the_environment(monkeypatch):
    monkeypatch.setenv("AGENTFIXTURE_PROFILE", "staging")
    assert selected_profile() == "staging"
    assert selected_profile("prod") == "prod"
    env = Env.from_config(CONFIG)
    modes = {c.name: c.mode for c in env.components}
    assert modes == {"teams": "sim", "email": "sim", "payments": "sandbox", "crm": "sandbox"}
    pay = next(c for c in env.components if c.name == "payments")
    assert isinstance(pay, Remote) and pay.command == ["vendor-mcp", "--test"]
    # the sandbox's own key variable is allowed past the tripwire; crm's URL host gets through egress
    assert env.allow_env == ["VENDOR_TEST_KEY", "CRM_TOKEN"]
    assert "crm.example.test" in env.egress_allow
    assert env.credentials == "error"


def test_real_profile_settings_and_metadata_from_the_virtual_component():
    env = Env.from_config(CONFIG, profile="prod")
    pay = next(c for c in env.components if c.name == "payments")
    assert pay.mode == "real" and pay.command == ["vendor-mcp", "--live"]  # string commands are split
    assert pay.defaults["get_charge"].mutating is False and pay.defaults["create_refund"].risk == "money"
    assert env.allow_env == ["SOME_VAR", "VENDOR_LIVE_KEY", "CRM_TOKEN"]
    assert env.egress_allow == ["crm.example.test"]  # egress: true, plus the remote's own host
    assert env.tick == 1.0
    assert isinstance(env.policy, Policy) and len(env.policy.rules) == 2


def test_tripwire_still_fires_in_sim_for_the_same_variable(monkeypatch):
    monkeypatch.setenv("VENDOR_LIVE_KEY", "sk_live_" + "a" * 24)
    cfg = {**CONFIG, "credentials": "error"}
    with pytest.raises(ProductionCredentialsError):
        Env.from_config(cfg, profile="test").run().start()


def test_resolve_modes_and_describe(tmp_path):
    assert resolve_modes(CONFIG, "staging")["payments"] == "sandbox"
    info = describe_profiles(CONFIG)
    assert list(info) == ["test", "staging", "prod"]
    assert info["prod"]["policy"] == ["read_only crm", "require_approval risk=money over 100"]
    assert info["test"]["credentials"] == "warn"
    with pytest.raises(ConfigError, match="No profile named 'nope'"):
        resolve_modes(CONFIG, "nope")
    # no profiles section: an implicit all-sim "test" profile
    assert resolve_modes({"components": {"payments": None}}, "test") == {"payments": "sim"}
    assert list(describe_profiles({"components": {}})) == ["test"]


def test_json_file_and_name_from_the_file(tmp_path):
    p = tmp_path / "acme.json"
    p.write_text(json.dumps({"components": {"payments": {"options": {"charges": CHARGES}}}}))
    env = Env.from_config(p)
    assert env.name == "acme" and env.source == {"config": str(p.resolve()), "profile": "test"}
    p2 = tmp_path / "agentfixture.json"
    p2.write_text("{}")
    assert Env.from_config(p2).name == "env"


def test_yaml_file(tmp_path):
    pytest.importorskip("yaml")
    p = tmp_path / "agentfixture.yaml"
    p.write_text(textwrap.dedent("""
        components:
          payments: {component: payments}
          bank:
            component: bank
            options: {accounts: [{id: OPS, name: Operating, balance: "100"}]}
        profiles:
          test: {default: sim}
    """))
    env = Env.from_config(str(p))
    assert [c.name for c in env.components] == ["payments", "bank"]
    empty = tmp_path / "empty.yml"
    empty.write_text("")
    assert Env.from_config(empty).components == []


def test_yaml_without_pyyaml(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)
    p = tmp_path / "agentfixture.yaml"
    p.write_text("components: {}\n")
    with pytest.raises(ImportError, match=r"agentfixture\[yaml\]"):
        load_config(p)


def test_load_errors(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "missing.yaml")
    p = tmp_path / "list.json"
    p.write_text("[1, 2]")
    with pytest.raises(ConfigError, match="top level"):
        load_config(p)


@pytest.mark.parametrize("cfg, match", [
    ({"componants": {}}, "unknown top-level"),
    ({"humans": []}, "humans"),
    ({"components": []}, "must be a mapping"),
    ({"components": {"default": "teams"}}, "reserved"),
    ({"components": {"x": 3}}, "component name or a mapping"),
    ({"components": {"x": {"component": "teams", "optons": {}}}}, "unknown key"),
    ({"components": {"x": {"options": [1]}}}, "options: must be a mapping"),
    ({"components": {"x": {"record": "no"}}}, "record: must be true or false"),
    ({"components": {"x": {"sandbox": "npx thing"}}}, "must be a mapping with command"),
    ({"components": {"x": {"sandbox": {"command": ["a"], "token": "t"}}}}, "unknown key"),
    ({"components": {"x": {"sandbox": {"command": ["a"], "url": "http://h"}}}}, "exactly one"),
    ({"profiles": []}, "profiles: must be a mapping"),
    ({"profiles": {"p": "sim"}}, "profiles.p: must be a mapping"),
    ({"profiles": {"p": {"teams": "sim"}}}, "no component named 'teams'"),
    ({"components": {"teams": None}, "profiles": {"p": {"teams": "fake"}}}, "mode must be one of"),
])
def test_validation_errors(cfg, match):
    with pytest.raises(ConfigError, match=match):
        load_config(cfg)


def test_build_errors():
    with pytest.raises(ConfigError, match="No installed component named 'nope'"):
        build_env({"components": {"x": "nope"}})
    with pytest.raises(ConfigError, match="can't import"):
        build_env({"components": {"x": "no.such.module:Thing"}})
    with pytest.raises(ConfigError, match="options"):
        build_env({"components": {"payments": {"options": {"colour": "red"}}}})
    with pytest.raises(ConfigError, match="didn't make a Component"):
        build_env({"components": {"x": "builtins:dict"}})
    with pytest.raises(ConfigError, match="payments.record: 'payments' has no recording proxy"):
        build_env({"components": {"payments": {"record": False}}})
    with pytest.raises(ConfigError, match="no sandbox: .* section"):
        build_env({"components": {"payments": None}, "profiles": {"s": {"default": "sandbox"}}}, "s")
    with pytest.raises(ConfigError, match="only a remote"):
        build_env({"components": {"crm": {"remote": {"url": "http://x"}}}})
    with pytest.raises(ConfigError, match="credentials"):
        build_env({"credentials": ["error"]})
    with pytest.raises(ConfigError, match="credentials"):
        build_env({"credentials": "loud"})
    with pytest.raises(ConfigError, match="policy"):
        build_env({"policy": {"allow": ["x"]}})


def test_import_path_components_and_egress_shapes(tmp_path):
    env = build_env({"components": {"pay": {"component": "agentfixture.components:Payments"}}, "egress": "api.x.test"})
    assert env.components[0].name == "pay" and env.egress_allow == ["api.x.test"]
    assert build_env({"egress": False}).egress_allow is None
    assert build_env({"egress": True}).egress_allow == []


def test_relative_cwd_is_resolved_against_the_config(tmp_path):
    p = tmp_path / "agentfixture.json"
    p.write_text(json.dumps({"components": {"crm": {"remote": {"command": ["srv"], "cwd": "servers"}}},
                             "profiles": {"real": {"default": "real"}}}))
    env = Env.from_config(p, "real")
    assert env.components[0].cwd == str((tmp_path / "servers").resolve())
    assert env.components[0].defaults == {}


def test_builder_from_config_lets_you_add_more():
    b = builder_from_config({"components": {"payments": None}})
    env = b.with_(Payments(name="payments2")).build()
    assert [c.name for c in env.components] == ["payments", "payments2"]


def test_only():
    env = Env.from_config(CONFIG)
    small = only(env, ["payments"])
    assert [c.name for c in small.components] == ["payments"] and len(env.components) == 4
    with pytest.raises(ConfigError, match="nope"):
        only(env, ["nope"])


def test_mcp_servers_for_a_config_file(tmp_path, monkeypatch):
    p = tmp_path / "agentfixture.json"
    p.write_text(json.dumps(CONFIG))
    run = Env.from_config(p, "test").run(seed=3)
    (entry,) = run.mcp_servers()
    assert entry["name"] == "agentfixture" and entry["mode"] == "sim" and entry["type"] == "stdio"
    assert entry["command"] == sys.executable
    assert entry["args"] == ["-m", "agentfixture.cli", "mcp", "--config", str(p.resolve()), "--profile", "test",
                             "--seed", "3"]
    assert entry["components"] == ["teams", "email", "payments", "crm"]

    monkeypatch.setenv("VENDOR_TEST_KEY", "sk_test_123")
    monkeypatch.setenv("CRM_TOKEN", "tok")
    run = Env.from_config(p, "staging").run()
    servers = run.mcp_servers()
    assert [s["name"] for s in servers] == ["agentfixture", "payments", "crm"]
    assert servers[0]["args"][-4:] == ["--only", "teams,email", "--seed", "0"]
    assert servers[1] == {"name": "payments", "mode": "sandbox", "components": ["payments"], "type": "stdio",
                          "command": "vendor-mcp", "args": ["--test"], "env": {"VENDOR_KEY": "sk_test_123"}}
    assert servers[2]["type"] == "http" and servers[2]["headers"] == {"Authorization": "Bearer tok"}
    cfg = mcp_config(servers)
    assert cfg["crm"] == {"type": "http", "url": "https://crm.example.test/mcp", "headers": {"Authorization": "Bearer tok"}}
    assert "name" not in cfg["payments"] and cfg["payments"]["command"] == "vendor-mcp"

    proxied = run.mcp_servers(proxy=True)
    assert len(proxied) == 1 and "--only" not in proxied[0]["args"] and proxied[0]["mode"] == "sandbox,sim"


def test_mcp_servers_routes_real_mode_through_agentfixture_by_default(monkeypatch):
    monkeypatch.setenv("VENDOR_LIVE_KEY", "x")
    monkeypatch.setenv("CRM_TOKEN", "x")
    run = Env.from_config(CONFIG, "prod").run()
    (entry,) = run.mcp_servers(target="pkg.envs:support")  # real mode and a policy: one proxied server
    assert entry["name"] == "agentfixture" and "--only" not in entry["args"]
    with pytest.warns(UserWarning, match="bypass the policy"):
        run.mcp_servers(target="pkg.envs:support", proxy=False)


def test_mcp_servers_needs_a_target_without_a_config_file():
    run = Env.builder("x").with_(Payments()).build().run()
    with pytest.raises(ValueError, match="target="):
        mcp_servers(run)
    (entry,) = run.mcp_servers(target="pkg.envs:support")
    assert entry["args"] == ["-m", "agentfixture.cli", "mcp", "pkg.envs:support", "--seed", "0"]
    assert Env.builder("y").build().run().mcp_servers() == []


# -- CLI -------------------------------------------------------------------------
def test_cli_profiles(tmp_path, capsys, monkeypatch):
    p = tmp_path / "agentfixture.json"
    p.write_text(json.dumps(CONFIG))
    monkeypatch.setenv("AGENTFIXTURE_PROFILE", "staging")
    assert cli.main(["profiles", str(p)]) == 0
    out = capsys.readouterr().out
    assert "(selected: staging" in out
    assert "* staging" in out and "  test" in out
    assert "payments  sandbox" in out.split("* staging")[1]
    assert "egress: deny all except api.anthropic.com" in out
    assert "egress: deny all except nothing" in out
    assert "policy: read_only crm" in out and "credentials: error" in out
    assert cli.main(["profiles", str(tmp_path / "nope.yaml")]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_profiles_string_egress(tmp_path, capsys):
    p = tmp_path / "agentfixture.json"
    p.write_text(json.dumps({"egress": "api.x.test"}))
    assert cli.main(["profiles", str(p)]) == 0
    assert "deny all except api.x.test" in capsys.readouterr().out


def test_cli_mcp_with_config(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import agentfixture.mcp_server as mcp_server

    served = {}
    monkeypatch.setattr(mcp_server, "serve", lambda env, seed=0, report_path=None: served.update(env=env, seed=seed))
    p = tmp_path / "agentfixture.json"
    p.write_text(json.dumps(CONFIG))
    assert cli.main(["mcp", "--config", str(p), "--profile", "test", "--only", "payments, teams", "--seed", "4"]) == 0
    assert [c.name for c in served["env"].components] == ["teams", "payments"] and served["seed"] == 4
    assert served["env"].source["profile"] == "test"
    assert cli.main(["mcp", "demo"]) == 0
    assert served["env"].name == "acme-refunds"
    with pytest.raises(SystemExit, match="not both"):
        cli.main(["mcp", "demo", "--config", str(p)])
    with pytest.raises(SystemExit, match="Give a TARGET"):
        cli.main(["mcp"])


def test_the_example_config_builds_in_every_profile():
    pytest.importorskip("yaml")
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "examples" / "agentfixture.yaml"
    for profile in describe_profiles(path):
        env = Env.from_config(path, profile)
        assert {c.name for c in env.components} == {"teams", "email", "orders", "payments", "bank"}
    env = Env.from_config(path, "prod")
    assert env.allow_env == ["PAYMENTS_LIVE_KEY"] and env.policy is not None
    with Env.from_config(path, "test").run() as run:
        assert run.call("orders_query", {"sql": "SELECT total FROM orders"})


# -- tool names, reset hooks and proxying ------------------------------------------
def _cfg(section, mode="sandbox", **extra):
    return {"components": {"crm": {"component": "payments", mode: {"command": ["srv"], **section}}},
            "profiles": {"p": {"default": "sim", "crm": "sandbox" if mode == "remote" else mode}}, **extra}


def wipe(component):  # used as reset: "test_profiles:wipe"
    component.wiped = True


def test_remote_sections_take_strip_prefix_rename_and_reset():
    env = Env.from_config(_cfg({"strip_prefix": "crm_", "rename": {"crm_q": "query"},
                                "reset": [{"tool": "delete_all", "args": {"confirm": True}}]}), "p")
    (r,) = env.components
    assert (r.strip_prefix, r.rename, r.reset_hook) == ("crm_", {"crm_q": "query"},
                                                        [{"tool": "delete_all", "args": {"confirm": True}}])
    env = Env.from_config(_cfg({"reset": f"{__name__}:wipe"}), "p")
    assert env.components[0].reset_hook is wipe


def test_a_shared_remote_section_never_resets_production():
    cfg = _cfg({"reset": [{"tool": "wipe"}]}, mode="remote")
    assert Env.from_config(cfg, "p").components[0].reset_hook == [{"tool": "wipe"}]  # sandbox
    cfg["profiles"]["p"]["crm"] = "real"
    assert Env.from_config(cfg, "p").components[0].reset_hook is None


@pytest.mark.parametrize("section, match", [
    ({"rename": ["a"]}, "rename: must be a mapping"),
    ({"strip_prefix": 3}, "strip_prefix: must be a string"),
    ({"reset": "nocolon"}, "reset: must be"),
    ({"reset": [{"args": {}}]}, "reset: must be"),
    ({"reset": f"{__name__}:missing"}, "can't import"),
])
def test_bad_remote_options(section, match):
    with pytest.raises(ConfigError, match=match):
        Env.from_config(_cfg(section), "p")


def test_reset_in_a_real_section_is_refused():
    with pytest.raises(ConfigError, match="real mode"):
        Env.from_config(_cfg({"reset": [{"tool": "wipe"}]}, mode="real"), "p")


def test_needs_proxy():
    from agentfixture.profiles import needs_proxy

    def run_with(*comps, policy=None):
        b = Env.builder("x")
        for c in comps:
            b.with_(c)
        if policy:
            b.policy(policy)
        return b.build().run()

    assert not needs_proxy(run_with(Payments()))
    assert not needs_proxy(run_with(Payments(), Remote("crm", command=["s"], mode="sandbox")))
    assert needs_proxy(run_with(Remote("crm", command=["s"], mode="real")))
    assert needs_proxy(run_with(Remote("crm", command=["s"], strip_prefix="crm_")))
    assert needs_proxy(run_with(Remote("crm", command=["s"], rename={"a": "b"})))
    assert needs_proxy(run_with(Remote("crm", command=["s"]), policy=Policy().deny("x_*")))
    assert not needs_proxy(run_with(Payments(), policy=Policy().deny("x_*")))  # nothing remote to bypass


def test_record_false_reaches_the_adapter():
    from agentfixture.adapters import Mailpit

    env = build_env({"components": {"email": {"component": "agentfixture.adapters:Mailpit", "record": False,
                                              "options": {"inbox": []}}}})
    comp = env.components[0]
    assert isinstance(comp, Mailpit) and comp.record is False
    env = build_env({"components": {"email": {"component": "agentfixture.adapters:Mailpit"}}})
    comp = env.components[0]
    assert comp.record is True
