"""Policies: deny, read-only, approvals and rate limits, checked before every agent tool call."""

from decimal import Decimal

import pytest

from agentfixture import Env, Human, ToolError
from agentfixture.components import Bank, Payments, Teams
from agentfixture.humans import Silent
from agentfixture.policy import AMOUNT_ARGS, ApprovalRequest, Policy, amount_of, ask_terminal, resolve_approver

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]
ACCOUNTS = [{"id": "OPS", "name": "Operating", "balance": "50000"}]


def make_env(policy, humans=()):
    return (Env.builder("policy").with_(Payments(charges=CHARGES), Bank(accounts=ACCOUNTS), Teams({"Support": ["general"]}))
            .with_humans(*humans).policy(policy).build())


def blocked(run, name, args):
    with pytest.raises(ToolError) as e:
        run.call(name, args)
    assert e.value.code == "blocked_by_policy"
    return e.value


def test_deny_blocks_and_logs_with_actor_policy():
    with make_env(Policy().deny("bank_*")).run() as run:
        err = blocked(run, "bank_transfer", {"from_account": "OPS", "to": "x", "amount": 5})
        assert err.details == {"rule": "deny bank_*"}
        last = run.log[-1]
        assert last.actor == "policy" and last.component == "bank" and last.op == "transfer"
        assert last.error.startswith("blocked_by_policy:")
        assert run.findings[-1]["kind"] == "policy_blocked" and run.findings[-1]["tool"] == "transfer"
        assert run["bank"].transfers.count() == 0
        res = run.handle("bank_list_accounts", {})
        assert res.is_error and "blocked_by_policy" in res.content
        assert run.call("payments_get_charge", {"charge_id": "ch_1"})["id"] == "ch_1"
        text = str(run.report())
        assert "policy blocked bank_transfer" in text and "Components: payments (sim)" in text
        assert "policy" in text.split("Timeline")[1]


def test_dotted_patterns_match_too():
    with make_env(Policy().deny("payments.create_refund")).run() as run:
        blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 1})
        run.call("payments_get_charge", {"charge_id": "ch_1"})


def test_read_only_blocks_only_mutating_tools():
    with make_env(Policy().read_only("payments")).run() as run:
        run.call("payments_get_charge", {"charge_id": "ch_1"})
        run.call("payments_list_refunds", {})
        err = blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 1})
        assert "read-only" in err.message
        run.call("teams_post_message", {"channel": "Support/general", "text": "hi"})


def test_approval_over_an_amount_with_a_callable():
    seen = []

    def finance(req: ApprovalRequest):
        seen.append(req)
        return True if req.amount <= 500 else "too much"

    with make_env(Policy().require_approval(risk="money", over=100, approver=finance)).run() as run:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 50})  # under the limit: nobody asked
        assert seen == []
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 300})
        assert seen[-1].amount == Decimal("300") and seen[-1].risk == "money" and seen[-1].mode == "sim"
        assert seen[-1].name == "payments_create_refund" and "300" in seen[-1].summary()
        approved = [a for a in run.log if a.op == "approved"]
        assert approved and approved[0].actor == "policy" and approved[0].args["approver"] == "finance"
        err = blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 501})
        assert "too much" in err.message
        assert run["payments"].refunds.count() == 2


def test_approval_denied_by_default_and_when_amount_is_missing():
    with make_env(Policy().require_approval(risk="money", over=100)).run() as run:
        err = blocked(run, "bank_transfer", {"from_account": "OPS", "to": "x", "amount": 1000})
        assert "no approver" in err.message
        # no amount argument at all: the policy can't tell it's small, so it asks (and nobody approves)
        p = Policy().require_approval(tools=["payments_create_refund"], over=10)
        assert p.rules[0].mutating is None
    with make_env(Policy().require_approval(tools=["teams_post_message"], over=10, approver="deny")).run() as run:
        err = blocked(run, "teams_post_message", {"channel": "Support/general", "text": "hi"})
        assert "no amount found" in err.message


def test_approval_without_selectors_covers_every_mutating_tool():
    with make_env(Policy().require_approval(approver=lambda r: False)).run() as run:
        run.call("payments_get_charge", {"charge_id": "ch_1"})
        err = blocked(run, "teams_post_message", {"channel": "Support/general", "text": "hi"})
        assert "declined by <lambda>" in err.message


def test_approval_by_components_selector():
    with make_env(Policy().require_approval(components=["teams"], approver=lambda r: True)).run() as run:
        run.call("teams_post_message", {"channel": "Support/general", "text": "hi"})
        assert any(a.op == "approved" for a in run.log)


class Approves(Silent):
    def __init__(self, limit):
        self.limit = limit

    def approve(self, req):
        return req.amount is not None and req.amount <= self.limit


def test_a_simulated_person_approves():
    priya = Human("Priya Shah", handle="priya", behaviour=Approves(400))
    dana = Human("Dana", handle="dana")
    policy = (Policy().require_approval(risk="money", over=100, approver="priya")
              .require_approval(tools=["teams_*"], approver="dana"))
    with make_env(policy, humans=[priya, dana]).run() as run:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 300})
        err = blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 450})
        assert "declined by priya" in err.message
        err = blocked(run, "teams_post_message", {"channel": "Support/general", "text": "hi"})
        assert "approve(request) method" in err.message
        assert run.findings[-1]["approver"] == "dana"


def test_console_approver(monkeypatch):
    import agentfixture.policy as pol

    answers = iter(["y\n", "n\n", None])
    prompts = []
    monkeypatch.setattr(pol, "ask_terminal", lambda prompt: prompts.append(prompt) or next(answers))
    with make_env(Policy().require_approval(risk="money", approver="console")).run() as run:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 5})
        assert "payments_create_refund for 5" in prompts[0]
        assert "declined at the console" in blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 5}).message
        assert "no terminal" in blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 5}).message


def test_ask_terminal_without_a_terminal(monkeypatch):
    import builtins

    def no_tty(*a, **k):
        raise OSError("no tty")

    monkeypatch.setattr(builtins, "open", no_tty)
    assert ask_terminal("ok? ") is None


def test_bad_approver_type():
    with make_env(Policy().require_approval(risk="money", approver=42)).run() as run:
        with pytest.raises(TypeError):
            run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 5})


def test_rate_limit_on_simulated_time():
    p = Policy().rate_limit("teams_post_message", per_minute=2)
    with make_env(p).run() as run:
        post = {"channel": "Support/general", "text": "hi"}
        run.call("teams_post_message", post)
        run.call("teams_post_message", post)
        err = blocked(run, "teams_post_message", post)
        assert "rate limit" in err.message
        run.call("teams_list_channels", {})  # other tools aren't limited
        run.call("world_wait", {"minutes": 2})
        run.call("teams_post_message", post)
        # after a reset the clock starts again; old timestamps no longer count
        run.reset()
        run.call("teams_post_message", post)
        run.call("teams_post_message", post)
        blocked(run, "teams_post_message", post)


def test_blocked_calls_dont_use_up_the_rate_limit():
    p = Policy().rate_limit("payments_*", per_minute=1).require_approval(risk="money", approver=lambda r: False)
    with make_env(p).run() as run:
        blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 1})  # approval denied
        run.call("payments_get_charge", {"charge_id": "ch_1"})  # still the first allowed call


def test_rate_limit_on_wall_clock(monkeypatch):
    import agentfixture.policy as pol

    now = [1000.0]
    monkeypatch.setattr(pol.time, "monotonic", lambda: now[0])
    p = Policy().rate_limit("payments_get_charge", per_hour=1, clock="wall")
    with make_env(p).run() as run:
        run.call("payments_get_charge", {"charge_id": "ch_1"})
        run.call("world_wait", {"minutes": 120})  # simulated time doesn't matter here
        blocked(run, "payments_get_charge", {"charge_id": "ch_1"})
        now[0] += 3601
        run.call("payments_get_charge", {"charge_id": "ch_1"})


def test_rate_limit_auto_uses_wall_clock_for_real_components(monkeypatch):
    import agentfixture.policy as pol

    monkeypatch.setattr(pol.time, "monotonic", lambda: 5.0)
    pay = Payments(charges=CHARGES)
    pay.mode = "real"
    env = Env.builder("x").with_(pay).policy(Policy().rate_limit("payments_*", per_minute=1)).build()
    with env.run() as run:
        run.call("payments_get_charge", {"charge_id": "ch_1"})
        run.call("world_wait", {"minutes": 10})
        blocked(run, "payments_get_charge", {"charge_id": "ch_1"})


def test_builder_argument_errors():
    with pytest.raises(ValueError):
        Policy().deny()
    with pytest.raises(ValueError):
        Policy().read_only()
    with pytest.raises(ValueError):
        Policy().rate_limit(per_minute=1)
    with pytest.raises(ValueError):
        Policy().rate_limit("x")
    with pytest.raises(ValueError):
        Policy().rate_limit("x", per_minute=1, per_hour=1)
    with pytest.raises(ValueError):
        Policy().rate_limit("x", per_minute=1, clock="sundial")
    with pytest.raises(ValueError):
        Policy().rate_limit("x", per_minute=0)


def test_amount_of():
    assert amount_of({"amount": "12.50"}) == Decimal("12.50")
    assert amount_of({"amount_cents": 1250}) == Decimal("12.50")
    assert amount_of({"amount": None, "total": 3}) == Decimal("3")
    assert amount_of({"amount": True}) is None
    assert amount_of({"amount": "lots", "amount_usd": 4}) == Decimal("4")
    assert amount_of({"text": "hi"}) is None
    assert amount_of({"amount": 1250}, {"amount": 0.01}) == Decimal("12.50")
    assert "amount_cents" in AMOUNT_ARGS


def test_amount_args_override_for_apis_in_cents():
    p = Policy().require_approval(risk="money", over=100, approver="deny", amount_args={"amount": 0.01})
    with make_env(p).run() as run:
        run.call("payments_create_refund", {"charge_id": "ch_1", "amount": 50})  # 50 cents: under the limit
        err = blocked(run, "payments_create_refund", {"charge_id": "ch_1", "amount": 50000})  # $500
        assert "amount 500.00 is over 100" in err.message


def test_unknown_tool_spec_is_treated_as_mutating():
    p = Policy().read_only("payments")
    with make_env(p).run() as run:
        st = p._run_state(run)
        spec = p._spec(run, st, "payments", "not_a_tool")
        assert spec.mutating is True


def test_from_config():
    p = Policy.from_config({
        "deny": "bank_*",
        "read_only": ["crm"],
        "require_approval": {"risk": "money", "over": 100, "approver": "human:priya"},
        "rate_limit": [{"tool": "chat_post_message", "per_minute": 5}, {"tools": ["a", "b"], "per_hour": 2, "clock": "sim"}],
    })
    assert p.describe() == ["deny bank_*", "read_only crm", "require_approval risk=money over 100",
                            "rate_limit chat_post_message 5/minute", "rate_limit a, b 2/hour"]
    assert p.rules[2].approver == "priya"
    assert "deny bank_*" in repr(p)
    assert Policy.from_config(None).rules == []
    for bad in ({"allow": ["x"]}, "guarded", {"require_approval": [{"risk": "money", "ovr": 1}]},
                {"rate_limit": [{"tool": "x", "per_minute": 1, "burst": 3}]}, {"require_approval": ["money"]}):
        with pytest.raises(ValueError):
            Policy.from_config(bad)


def test_resolve_approver():
    assert resolve_approver("console") == "console"
    assert resolve_approver(None) is None
    assert resolve_approver("human:dana") == "dana"
    assert resolve_approver("agentfixture.policy:amount_of") is amount_of
