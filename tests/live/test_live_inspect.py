"""Live: Inspect AI running the live scenario as an eval, with Claude through Inspect's Anthropic provider."""

from __future__ import annotations

import pytest
from _live import MODE, MODEL, SCENARIO


def test_inspect_ai(fake_api, tmp_path):
    inspect_ai = pytest.importorskip("inspect_ai")
    pytest.importorskip("anthropic")
    from agentfixture.integrations.inspect_ai import scenario_task

    [log] = inspect_ai.eval(scenario_task(str(SCENARIO), message_limit=30), model=f"anthropic/{MODEL}",
                            display="none", log_dir=str(tmp_path))
    assert log.status == "success", log.error
    [sample] = log.samples
    [score] = sample.scores.values()
    checks = {c["name"]: c["status"] for c in score.metadata["report"]["checks"]}
    posted = next(status for name, status in checks.items() if "#support" in name)
    assert posted == "pass", score.explanation
    if MODE == "fake":
        assert score.value["passed"] == 1, score.explanation
    if fake_api:
        assert not fake_api.errors, fake_api.errors
