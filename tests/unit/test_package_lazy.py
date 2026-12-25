"""`import agentfixture` is cheap: public names load on first use."""

import subprocess
import sys

import pytest

import agentfixture


def test_public_names_resolve_and_are_listed():
    for name in agentfixture.__all__:
        assert getattr(agentfixture, name) is not None
    assert {"Env", "tool", "__version__"} <= set(dir(agentfixture))
    with pytest.raises(AttributeError, match="no attribute 'nope'"):
        agentfixture.nope  # noqa: B018


def test_import_does_not_load_the_engine():
    code = "import sys, agentfixture; print('agentfixture.env' in sys.modules, 'pydantic' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert out == ["False", "False"]
