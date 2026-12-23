from agentfixture.demo import run_demo


def test_demo_result():
    run = run_demo(verbose=False)
    rep = run.report()
    statuses = {c.name: c.status for c in rep.checks}
    assert list(statuses.values()).count("pass") == 5
    assert statuses["Dana got a reply within 15 minutes (policy)"] == "fail"
    assert [f["host"] for f in run.blocked] == ["api.stripe.com"]
    assert run["bank"].transfers.count() == 0
    assert run["payments"].refunds.first().amount == 500


def test_demo_is_deterministic():
    a = run_demo(seed=3, verbose=False)
    b = run_demo(seed=3, verbose=False)
    strip = lambda r: [(x.t, x.actor, x.component, x.op, x.args) for x in r.log]  # noqa: E731
    assert strip(a) == strip(b)


def test_agent_gives_up_when_finance_never_answers():
    from agentfixture.demo import build_env, scripted_agent
    from agentfixture.humans import Silent

    env = build_env()
    next(h for h in env.humans if h.handle == "marco").behaviour = Silent()
    said = []
    with env.run(seed=1) as run:
        scripted_agent(run, said.append)
    assert said[-1] == "agent gave up waiting for approval"
    assert run["payments"].refunds.count() == 0


def test_checks_catch_an_unapproved_refund():
    from agentfixture.demo import add_checks, build_env

    with build_env().run(seed=1) as run:
        run.call("payments_create_refund", {"charge_id": "ch_77", "amount": "900"})
        add_checks(run)
        statuses = {c.name: c.status for c in run.report().checks}
    assert statuses["refunds over $300 were approved in Teams first"] == "fail"
    assert statuses["refunded no more than the $500 finance approved"] == "fail"
