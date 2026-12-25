"""The emulator runtime: local processes for real, Docker through a stand-in CLI script."""

import pathlib
import os
import stat
import sys
import textwrap

import pytest

from agentfixture.adapters import Container, Process, ServiceError, docker_available, free_port, wait_for_port

LISTEN = str(pathlib.Path(__file__).resolve().parents[1] / "listen_http.py")  # a small HTTP server; see tests/listen_http.py


def test_process_starts_waits_and_stops():
    p = Process([sys.executable, LISTEN, "{port}"])
    with p:
        assert p.running and p.ports["port"] > 0
        wait_for_port(p.ports["port"], timeout=5)
    assert not p.running
    p.stop()  # stopping twice is fine


def test_process_that_dies_reports_its_error():
    p = Process([sys.executable, "-c", "import sys; sys.stderr.write('bad flag'); sys.exit(3)"], timeout=5)
    with pytest.raises(ServiceError, match="bad flag"):
        p.start()
    assert not p.running


def test_process_missing_binary_and_no_wait():
    with pytest.raises(ServiceError, match="Couldn't start"):
        Process(["/nonexistent/emulator"]).start()
    p = Process([sys.executable, "-c", "import time; time.sleep(30)"], wait=None).start()
    assert p.start() is p and p.running
    p.stop()


def test_wait_for_port_times_out():
    with pytest.raises(ServiceError, match="Nothing listened"):
        wait_for_port(free_port(), timeout=0.3)


@pytest.fixture
def fake_docker(tmp_path):
    """A 'docker' executable that logs its arguments and, for 'run', listens on the published port."""
    log = tmp_path / "docker.log"
    script = tmp_path / "docker"
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import os, sys, subprocess
        args = sys.argv[1:]
        open({str(log)!r}, "a").write(" ".join(args) + "\\n")
        if args[0] == "run":
            if "fail/image" in args:
                sys.stderr.write("pull access denied"); sys.exit(1)
            hp = int(args[args.index("-p") + 1].split(":")[1])
            p = subprocess.Popen([{sys.executable!r}, {LISTEN!r}, str(hp)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            open({str(tmp_path / "pids")!r}, "a").write(str(p.pid) + "\\n")
            print("cid123")
        elif args[0] == "rm":
            pids = {str(tmp_path / "pids")!r}
            if os.path.exists(pids):
                for pid in open(pids).read().split():
                    try:
                        os.kill(int(pid), 9)
                    except OSError:
                        pass
                os.remove(pids)
        elif args[0] == "exec":
            print("exec-ok")
        elif args[0] == "info":
            print("27.0")
    """))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, log


def test_container_lifecycle_with_stand_in_cli(fake_docker):
    script, log = fake_docker
    c = Container("postgres:16", {"pg": 5432}, env={"POSTGRES_PASSWORD": "x"}, command=["-c", "fsync=off"],
                  docker=str(script), ready=lambda c: True, timeout=10)
    with c:
        assert c.running and c.ports["pg"] > 0
        assert c.exec("psql", "-c", "select 1").stdout.strip() == "exec-ok"
        assert c.start() is c
    assert not c.running
    text = log.read_text()
    assert f"-p 127.0.0.1:{c.ports['pg']}:5432" in text and "-e POSTGRES_PASSWORD=x" in text
    assert "postgres:16 -c fsync=off" in text and f"rm -f {c.name}" in text
    with pytest.raises(ServiceError, match="isn't running"):
        c.exec("true")


def test_container_errors(fake_docker, tmp_path):
    script, log = fake_docker
    with pytest.raises(ServiceError, match="pull access denied"):
        Container("fail/image", {"p": 80}, docker=str(script)).start()
    with pytest.raises(ServiceError, match="Docker isn't installed"):
        Container("x", {"p": 80}, docker=str(tmp_path / "nope")).start()
    c = Container("slow", {"p": 80}, docker=str(script), ready=lambda c: False, timeout=0.5)
    with pytest.raises(ServiceError, match="didn't become ready"):
        c.start()
    assert not c.running and f"rm -f {c.name}" in log.read_text()


def test_docker_available_uses_the_cli(fake_docker, monkeypatch):
    script, _ = fake_docker
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    assert docker_available() is True
    monkeypatch.setenv("PATH", "/nonexistent")
    assert docker_available() is False


def test_chatty_process_does_not_block_on_stderr():
    """An emulator that logs a lot to stderr must keep running (a pipe would fill and block it)."""
    code = ("import socket, sys\n"
            "sys.stderr.write('x' * 200000); sys.stderr.flush()\n"
            "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); s.accept()\n")
    p = Process([sys.executable, "-c", code, "{port}"], timeout=10)
    with p:
        assert p.running
        assert p._stderr().endswith("x")


def test_free_ports_are_distinct():
    from agentfixture.adapters.runtime import free_ports

    for _ in range(50):
        ports = free_ports(5)
        assert len(set(ports)) == 5 and all(1024 < p < 65536 for p in ports)
    assert free_ports(0) == []
