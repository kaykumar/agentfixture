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
