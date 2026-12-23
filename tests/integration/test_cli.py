import subprocess
import sys

from agentfixture.cli import main


def test_demo_cli(capsys, tmp_path):
    assert main(["demo", "--quiet", "--save", str(tmp_path / "r.jsonl")]) == 0
    out = capsys.readouterr().out
    assert "5/6 passed" in out and (tmp_path / "r.jsonl").exists()


def test_components_cli(capsys):
    assert main(["components"]) == 0
    assert "teams" in capsys.readouterr().out


def test_scaffold_creates_working_package(tmp_path):
    assert main(["new", "component", "robin_hood", "--dir", str(tmp_path)]) == 0
    root = tmp_path / "agentfixture-robin-hood"
    assert (root / "pyproject.toml").exists()
    # the generated tests pass against the generated component
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", str(root / "tests")],
                       env={"PYTHONPATH": str(root / "src"), "PATH": ""}, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert main(["new", "component", "robin_hood", "--dir", str(tmp_path)]) == 2
