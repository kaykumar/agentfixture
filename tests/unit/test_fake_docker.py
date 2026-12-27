"""agentfixture.testkit.fake_docker: the stand-in docker CLI adapter tests use where Docker isn't running.

Most tests call its ``main()`` in this process (the generated ``docker`` script runs the same function), so the
stand-in servers it starts are children of the test process."""

import json
import os
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from agentfixture.adapters import Container, ServiceError, docker_available, wait_for_port
from agentfixture.adapters.runtime import free_ports
from agentfixture.testkit import fake_docker as fd

STANDIN = [sys.executable, str(Path(__file__).resolve().parents[1] / "adapter_standin.py")]
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(port, path="/"):
    with _OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
        return r.status, json.loads(r.read() or b"null")


@pytest.fixture
def docker(tmp_path):
    fake = fd.fake_docker(tmp_path, servers={
        "example/items": [*STANDIN, "{port}"],
        "example/items:special": [*STANDIN, "{port_9000}"],
        "broken/": ["/nonexistent/emulator", "{port}"],
    }, fail=["missing/"])
    yield fake
    fake.stop_all()


def cli(fake, *args):
    return fd.main(list(args), str(fake.path.parent / "fake-docker.json"))


def test_the_script_is_a_docker_cli(docker, monkeypatch):
    assert repr(docker).startswith("<FakeDocker ") and docker.bin_dir == docker.path.parent
    r = subprocess.run([str(docker.path), "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True)
    assert r.returncode == 0 and "fake" in r.stdout
    assert docker.path_env("/usr/bin") == f"{docker.bin_dir}{os.pathsep}/usr/bin"
    assert docker.path_env("") == str(docker.bin_dir)
    monkeypatch.setenv("PATH", docker.path_env())
    assert docker_available() is True
    c = Container("example/items:1", {"port": 9000}, docker=str(docker.path), timeout=10)
    with c:
        assert get(c.ports["port"], "/health") == (200, {"status": "ok"})
        assert docker.running() == [c.name]
    assert docker.running() == []
    assert [a[0] for a in docker.commands()] == ["info", "info", "run", "rm"]


def test_run_parses_docker_flags(docker, capsys):
    host, extra = free_ports(2)
    assert cli(docker, "run", "-d", "--rm", "-it", "--name=web", "--label", "agentfixture=1", "-l", "x=y",
               "-p", f"127.0.0.1:{host}:9000/tcp", "--publish", f"{extra}:9001", "-p", "9002", "-e", "ITEMS_A=1",
               "--env=ITEMS_B=2", "--network", "none", "example/items:special", "serve", "--fast") == 0
    assert len(capsys.readouterr().out.strip()) == 64
    wait_for_port(host, timeout=10)
    env = get(host, "/env")[1]["env"]
    assert env["ITEMS_A"] == "1" and env["ITEMS_B"] == "2" and env["FAKE_DOCKER_IMAGE"] == "example/items:special"
    assert json.loads(env["FAKE_DOCKER_PORTS"]) == {"9000": host, "9001": extra}
    assert json.loads(env["FAKE_DOCKER_COMMAND"]) == ["serve", "--fast"]
    [run] = docker.runs()
    assert run["name"] == "web" and run["labels"] == ["agentfixture=1", "x=y"] and run["command"] == ["serve", "--fast"]
    assert run["ports"] == {9000: host, 9001: extra} and run["args"][0] == "run"
    assert cli(docker, "ps") == 0 and capsys.readouterr().out.split() == ["web"]
    assert cli(docker, "run", "--name", "web", "example/items:1") == 125
    assert "already in use" in capsys.readouterr().err
    assert cli(docker, "stop", "web") == 0 and capsys.readouterr().out.split() == ["web"]
    assert docker.running() == []


def test_images_without_a_server_get_an_http_server_on_every_port(docker):
    a, b = free_ports(2)
    assert cli(docker, "run", "--name", "plain", "-p", f"127.0.0.1:{a}:80", "-p", f"127.0.0.1:{b}:81", "nginx:1") == 0
    wait_for_port(a, timeout=10)
    wait_for_port(b, timeout=10)
    assert get(a, "/whatever") == (200, {}) and get(b) == (200, {})
    req = urllib.request.Request(f"http://127.0.0.1:{a}/x", data=b'{"k": 1}', method="POST")
    with _OPENER.open(req, timeout=10) as r:
        assert r.read() == b"{}"
    head = urllib.request.Request(f"http://127.0.0.1:{a}/x", method="HEAD")
    with _OPENER.open(head, timeout=10) as r:
        assert r.status == 200 and r.read() == b""
    assert cli(docker, "rm", "-f", "plain") == 0


def test_failures(docker, capsys):
    assert cli(docker, "run", "-d", "missing/image:1") == 125
    assert "pull access denied for missing/image:1" in capsys.readouterr().err
    assert cli(docker, "run", "-d") == 125 and "requires at least 1 argument" in capsys.readouterr().err
    assert cli(docker, "run", "--name", "b", "-p", "127.0.0.1:1234:80", "broken/thing") == 127
    assert "failed to start /nonexistent/emulator" in capsys.readouterr().err
    assert cli(docker, "exec", "x", "true") == 1 and "docker exec" in capsys.readouterr().err
    assert cli(docker, "kill", "nobody") == 1 and "No such container: nobody" in capsys.readouterr().err
    assert cli(docker, "rm", "-f", "nobody") == 0  # rm -f doesn't mind
    assert cli(docker) == 0 and cli(docker, "pull", "x") == 0 and cli(docker, "version") == 0
    c = Container("missing/x:1", {"port": 80}, docker=str(docker.path))
    with pytest.raises(ServiceError, match="pull access denied"):
        c.start()


def test_stop_handles_a_stale_or_empty_pid_file(docker):
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()  # a process that has exited (and been reaped): nothing to stop
    (docker.state / "stale.pid").write_text(str(gone.pid))
    (docker.state / "empty.pid").write_text("")
    assert docker.running() == ["empty", "stale"]
    docker.stop_all()
    assert docker.running() == []


def test_a_container_that_publishes_nothing(docker, capsys):
    assert cli(docker, "run", "--name", "quiet", "busybox") == 0
    assert docker.running() == ["quiet"]
    assert cli(docker, "rm", "-f", "quiet") == 0 and docker.running() == []
    assert docker.commands()[-1] == ["rm", "-f", "quiet"]


def test_stand_in_server_skips_the_reverse_dns_lookup(monkeypatch):
    import socket

    def boom(*a):
        raise AssertionError("getfqdn must not be called")

    monkeypatch.setattr(socket, "getfqdn", boom)
    server = fd.StandInServer(("127.0.0.1", 0), fd._Anything)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        assert server.server_name == "localhost" and get(server.server_port) == (200, {})
    finally:
        server.shutdown()
        server.server_close()


def test_no_log_yet(tmp_path):
    fake = fd.fake_docker(tmp_path / "new")
    assert fake.commands() == [] and fake.runs() == [] and fake.running() == []
