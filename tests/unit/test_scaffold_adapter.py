"""``agentfixture new adapter``: the generated package imports, and its own test suite passes without Docker."""

import importlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

import agentfixture
from agentfixture.adapters.sdk import Adapter
from agentfixture.cli import main
from agentfixture.scaffold import new_adapter

SRC = str(Path(__file__).resolve().parents[2] / "src")


def _load(root: Path, name: str, monkeypatch):
    monkeypatch.syspath_prepend(str(root / "src"))
    module = f"agentfixture_{name}"
    sys.modules.pop(module, None)
    return importlib.import_module(module)


def _run_generated_tests(root: Path) -> str:
    # PATH is empty, so there is no docker: the real-Docker tests skip and the unit tests use the fake docker CLI.
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs", str(root / "tests")],
                       env={"PYTHONPATH": f"{root / 'src'}:{SRC}", "PATH": ""}, capture_output=True, text=True,
                       timeout=600)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def test_generated_package(tmp_path, monkeypatch):
    root = new_adapter("wire-mock", tmp_path, image="wiremock/wiremock:3.9.1", port=8080,
                       ready_path="/__admin/health", binary="wiremock")
    assert root.name == "agentfixture-wire-mock"
    files = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
    assert files == ["README.md", "pyproject.toml", "src/agentfixture_wire_mock/__init__.py", "tests/standin.py",
                     "tests/test_adapter.py", "tests/test_docker.py"]
    for path in root.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert not re.search(r"__[A-Z][A-Z_]*__", text), f"unreplaced token in {path}"
    pyproject = (root / "pyproject.toml").read_text()
    assert 'wire_mock = "agentfixture_wire_mock:WireMock"' in pyproject
    assert f'"agentfixture>={agentfixture.__version__}"' in pyproject
    code = (root / "src/agentfixture_wire_mock/__init__.py").read_text()
    assert code.count("TODO") >= 5 and 'WireMock(binary="wiremock")' in code
    assert "StandInServer" in (root / "tests/standin.py").read_text()
    assert "WRITING_ADAPTERS.md" in (root / "README.md").read_text()

    mod = _load(root, "wire_mock", monkeypatch)
    cls = mod.WireMock
    assert issubclass(cls, Adapter) and cls.mode == "emulator" and cls.name == "wire_mock"
    assert cls.image == "wiremock/wiremock:3.9.1" and cls.container_ports == {"port": 8080}
    assert cls.ready_path == "/__admin/health" and cls.examples == [("api_get", {"path": "/__admin/health"})]
    adapter = cls()
    assert {t.name: t.mutating for t in adapter.tools()} == {"api_get": False, "api_send": True}
    assert adapter.environ() == {}

    out = _run_generated_tests(root)
    assert "7 passed, 2 skipped" in out and "needs a running Docker daemon" in out


def test_without_a_binary_and_with_defaults(tmp_path):
    root = new_adapter("httpbin", tmp_path, image="kennethreitz/httpbin:latest", port=80)
    code = (root / "src/agentfixture_httpbin/__init__.py").read_text()
    assert 'Httpbin(binary="<command>")' in code and 'ready_path = "/"' in code and '"HTTPBIN_URL"' in code
    _run_generated_tests(root)


@pytest.mark.parametrize("kwargs, match", [
    (dict(name="1bad"), "Name must start with a letter"),
    (dict(image=""), "--image must be a Docker image"),
    (dict(image="a b"), "--image must be a Docker image"),
    (dict(image="--rm"), "--image must be a Docker image"),
    (dict(port=0), "--port must be"),
    (dict(port=70000), "--port must be"),
    (dict(ready_path="health"), "--ready-path must be a URL path"),
    (dict(ready_path='/"x'), "--ready-path must be a URL path"),
    (dict(binary=" "), "--binary must be a command"),
    (dict(binary='we"ird'), "--binary must be a command"),
])
def test_mistakes(kwargs, match, tmp_path):
    args = {"name": "emu", "image": "example/emu:1", "port": 8080, **kwargs}
    with pytest.raises(ValueError, match=match):
        new_adapter(where=tmp_path, **args)


def test_cli(tmp_path, capsys):
    assert main(["new", "adapter", "emu", "--image", "example/emu:1", "--port", "9000", "--ready-path", "/health",
                 "--binary", "emu", "--dir", str(tmp_path)]) == 0
    assert "Created" in capsys.readouterr().out and (tmp_path / "agentfixture-emu" / "tests" / "standin.py").exists()
    assert main(["new", "adapter", "emu", "--image", "example/emu:1", "--port", "9000", "--dir", str(tmp_path)]) == 2
    assert "already exists" in capsys.readouterr().err
    assert main(["new", "adapter", "emu2", "--port", "9000", "--dir", str(tmp_path)]) == 2
    assert "needs --image" in capsys.readouterr().err
    assert main(["new", "adapter", "emu2", "--image", "x:1", "--dir", str(tmp_path)]) == 2
    assert main(["new", "adapter", "emu2", "--image", "x:1", "--port", "1", "--engine", "crm", "--dir", str(tmp_path)]) == 2
    assert "for `agentfixture new flavour`" in capsys.readouterr().err
    assert main(["new", "component", "comp2", "--image", "x:1", "--dir", str(tmp_path)]) == 2
    assert "--image is for `agentfixture new adapter`" in capsys.readouterr().err
    assert main(["new", "flavour", "fl2", "--port", "1", "--binary", "b", "--dir", str(tmp_path)]) == 2
    assert "--port, --binary are for `agentfixture new adapter`" in capsys.readouterr().err
