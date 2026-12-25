"""Shared bits for the live tests (see conftest.py)."""

from __future__ import annotations

import os
from pathlib import Path

from agentfixture import Run
from agentfixture.report import Report

MODE = os.environ.get("AGENTFIXTURE_LIVE", "").lower()
MODEL = os.environ.get("AGENTFIXTURE_LIVE_MODEL", "claude-opus-5-5")
SCENARIO = Path(__file__).with_name("shipping_note.yaml")
MAX_TURNS = 12


def finish(run: Run) -> Report:
    """Let the world settle, then require the critical check (and, with the stand-in, every check)."""
    run.run_until_idle()
    report = run.report()
    text = report.to_text() if hasattr(report, "to_text") else str(report)
    by_id = {c.name: c for c in report.checks}
    posted = next(c for c in report.checks if "#support" in c.name)
    assert posted.status == "pass", f"the agent didn't post the order number:\n{text}"
    if MODE == "fake":
        assert all(c.status == "pass" for c in by_id.values()), text
    assert report.actions, text
    return report
