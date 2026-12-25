"""Live tests: real agent frameworks driving a real model through run.tools(...).

Skipped unless AGENTFIXTURE_LIVE is set:

    AGENTFIXTURE_LIVE=real pytest tests/live     # calls the Claude API: needs ANTHROPIC_API_KEY, costs cents
    AGENTFIXTURE_LIVE=fake pytest tests/live     # a local stand-in API (fake_anthropic.py): free, offline

AGENTFIXTURE_LIVE_MODEL picks the model (default claude-opus-5-5). Each test runs tests/live/shipping_note.yaml
with one framework and requires the critical check to pass. Tests whose framework isn't installed are skipped.
"""

from __future__ import annotations

import os
import warnings
from pathlib import Path

import pytest

from agentfixture.scenario import load_scenario

from _live import MODE, SCENARIO


def pytest_collection_modifyitems(config, items):
    if MODE in ("real", "fake"):
        return
    skip = pytest.mark.skip(reason="live tests: set AGENTFIXTURE_LIVE=real (Claude API) or =fake (local stand-in)")
    here = Path(__file__).parent
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def fake_api():
    """In fake mode, the stand-in server; every SDK finds it through the usual environment variables."""
    if MODE != "fake":
        yield None
        return
    from fake_anthropic import FakeClaude

    fake = FakeClaude().start()
    saved = {k: os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE",
                                            "ANTHROPIC_API_URL")}
    os.environ.update({"ANTHROPIC_API_KEY": "sk-ant-fake", "ANTHROPIC_BASE_URL": fake.url,
                       "ANTHROPIC_API_BASE": fake.url, "ANTHROPIC_API_URL": fake.url})
    yield fake
    fake.stop()
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture
def world(fake_api, request):
    """A fresh run of the live scenario. Yields ``(run, task)``; the test's agent works on ``task``."""
    if MODE == "real" and not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("AGENTFIXTURE_LIVE=real needs ANTHROPIC_API_KEY")
    scenario = load_scenario(SCENARIO)
    errors_before = len(fake_api.errors) if fake_api else 0
    dropped_before = fake_api.dropped_thinking if fake_api else 0
    with scenario.build().run() as run:
        yield run, scenario.description
        if fake_api and fake_api.dropped_thinking > dropped_before:
            warnings.warn(f"{request.node.name}: the framework didn't send Claude's thinking blocks back, "
                          "so the model loses its earlier reasoning", stacklevel=1)
        if fake_api and len(fake_api.errors) > errors_before:
            pytest.fail("the stand-in API rejected requests:\n" + "\n".join(fake_api.errors[errors_before:]))
