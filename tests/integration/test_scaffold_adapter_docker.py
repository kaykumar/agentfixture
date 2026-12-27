"""``agentfixture new adapter``'s real-Docker test, run against a real image. Skipped when Docker isn't running.

The generated package is an adapter for nginx here: any HTTP server will do, because the generated tools are
generic until their author replaces them.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentfixture.adapters import docker_available
from agentfixture.scaffold import new_adapter

pytestmark = pytest.mark.skipif(not docker_available(), reason="needs a running Docker daemon")

SRC = str(Path(__file__).resolve().parents[2] / "src")


def test_generated_docker_tests_pass_against_a_real_image(tmp_path):
    root = new_adapter("web", tmp_path, image="nginx:1.27-alpine", port=80, ready_path="/")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root / "src"), SRC])}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs",
                        str(root / "tests" / "test_docker.py")], env=env, capture_output=True, text=True, timeout=900)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 passed" in r.stdout
