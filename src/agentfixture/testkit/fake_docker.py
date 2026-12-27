"""A stand-in ``docker`` CLI, so an adapter's container mode can be tested where Docker isn't running.

``docker run`` starts no container: it starts a local process that stands in for the emulator, listening on the
host ports the adapter published (``-p 127.0.0.1:HOST:CONTAINER``). ``docker rm -f`` stops it. Every command line is
logged, so tests can check what the adapter asked Docker for::

    import sys
    from agentfixture.testkit.fake_docker import fake_docker

    def test_container_mode(tmp_path):
        docker = fake_docker(tmp_path, servers={"wiremock/wiremock": [sys.executable, "tests/standin.py", "{port}"]})
        with Env.builder("t").with_(WireMock(docker=str(docker.path))).build().run() as run:
            ...
        assert docker.runs()[0]["image"] == "wiremock/wiremock:3.9.1"
        assert docker.running() == []                 # the adapter removed its container

``servers`` maps an image (or the start of its name) to the command that stands in for it. The command may use
``{port}`` (the first published host port), ``{port_<container port>}`` (e.g. ``{port_8025}``), ``{name}`` and
``{image}``; it gets the container's ``-e`` variables in its environment, plus ``FAKE_DOCKER_IMAGE``,
``FAKE_DOCKER_COMMAND`` (the container command, as JSON) and ``FAKE_DOCKER_PORTS`` (container port -> host port, as
JSON). Images without a server get a tiny HTTP server on every published port that answers ``200 {}`` to anything.
Images listed in ``fail`` make ``docker run`` fail as a missing image would.

Write stand-in servers with ``StandInServer``: it skips the reverse DNS lookup ``http.server`` does at startup, which
can stall for longer than an adapter's startup timeout on macOS CI runners.

Standard library only, and this file must not import the rest of agentfixture: the generated ``docker`` script runs
it directly. POSIX only (the script is an executable with a ``#!`` line).
"""

from __future__ import annotations

import json
import os
import signal
import socketserver
import stat
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = ["FakeDocker", "StandInServer", "fake_docker", "serve"]

_VALUE_FLAGS = {"--name", "--label", "-l", "-p", "--publish", "-e", "--env", "--network", "--net", "-v", "--volume",
                "--add-host", "--entrypoint", "-w", "--workdir", "-u", "--user", "--memory", "-m", "--cpus",
                "--platform", "--cap-add", "--cap-drop", "--security-opt", "--tmpfs", "--mount", "--hostname", "-h",
                "--env-file", "--dns", "--ulimit", "--shm-size", "--pull", "--restart", "--stop-signal", "--init-path"}


class StandInServer(ThreadingHTTPServer):
    """An HTTP server for stand-ins: threaded, reuses its address, and doesn't look up its own host name.

    ``HTTPServer.server_bind`` calls ``socket.getfqdn()``, a reverse DNS lookup that can stall for 30 seconds or more
    on macOS CI runners. Stand-ins only listen on 127.0.0.1, so it is skipped.
    """

    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", int(self.server_address[1])


def serve(handler: type[BaseHTTPRequestHandler], port: int, host: str = "127.0.0.1") -> None:
    """Serve ``handler`` on ``host:port`` until the process is stopped (``docker rm -f`` sends SIGTERM)."""
    server = StandInServer((host, port), handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


class _Anything(BaseHTTPRequestHandler):
    """Answers ``200 {}`` to every request: the stand-in for images that have no server of their own."""

    def _ok(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b"{}")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _ok

    def log_message(self, *args: Any) -> None:
        pass


class FakeDocker:
    """A stand-in ``docker`` executable at ``path``; ``log`` holds every command line it was given."""

    def __init__(self, path: Path, log: Path, state: Path):
        self.path = path
        self.log = log
        self.state = state

    def __repr__(self) -> str:
        return f"<FakeDocker {self.path}>"

    @property
    def bin_dir(self) -> Path:
        """The directory holding the ``docker`` script, to put first on ``PATH``."""
        return self.path.parent

    def path_env(self, path: str | None = None) -> str:
        """A ``PATH`` value with the stand-in first: ``monkeypatch.setenv("PATH", docker.path_env())``."""
        rest = os.environ.get("PATH", "") if path is None else path
        return f"{self.bin_dir}{os.pathsep}{rest}" if rest else str(self.bin_dir)

    def commands(self) -> list[list[str]]:
        """Every command line received, oldest first: ``[["info", ...], ["run", "-d", ...], ["rm", "-f", ...]]``."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def runs(self) -> list[dict[str, Any]]:
        """Each ``docker run``, parsed: ``image``, ``name``, ``ports`` (container port -> host port), ``env``,
        ``labels``, ``command`` and ``args`` (the whole command line)."""
        out = []
        for argv in self.commands():
            if argv and argv[0] == "run":
                run = _parse_run(argv)
                run["args"] = argv
                out.append(run)
        return out

    def running(self) -> list[str]:
        """Names of the containers started and not removed yet."""
        return sorted(p.stem for p in self.state.glob("*.pid"))

    def stop_all(self) -> None:
        """Stop every stand-in still running (for a test's cleanup)."""
        for name in self.running():
            _stop(self.state, name)


def fake_docker(directory: str | os.PathLike[str], servers: Mapping[str, Sequence[str]] | None = None, *,
                fail: Sequence[str] = ()) -> FakeDocker:
    """Write a stand-in ``docker`` executable into ``directory`` and return it. See the module's docstring."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    state = root / "fake-docker-state"
    state.mkdir(exist_ok=True)
    log = root / "fake-docker.log"
    config = root / "fake-docker.json"
    config.write_text(json.dumps({"servers": {k: list(v) for k, v in (servers or {}).items()}, "fail": list(fail),
                                  "log": str(log), "state": str(state)}))
    script = root / "docker"
    script.write_text(
        f"#!{sys.executable}\n"
        "import runpy, sys\n"
        f"main = runpy.run_path({str(Path(__file__).resolve())!r}, run_name='agentfixture_fake_docker')['main']\n"
        f"sys.exit(main(sys.argv[1:], {str(config)!r}))\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return FakeDocker(script, log, state)


# -- the docker CLI itself (runs in the script's process) ----------------------------------------------------------

def _parse_run(argv: Sequence[str]) -> dict[str, Any]:
    name, ports, env, labels = "", {}, {}, []
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        flag, has_value, value = argv[i].partition("=")
        if not has_value and flag in _VALUE_FLAGS:
            value = argv[i + 1] if i + 1 < len(argv) else ""
            i += 1
        i += 1
        if flag == "--name":
            name = value
        elif flag in ("-p", "--publish"):
            parts = value.split("/")[0].split(":")
            if len(parts) >= 2:
                ports[int(parts[-1])] = int(parts[-2])
        elif flag in ("-e", "--env"):
            k, _, v = value.partition("=")
            env[k] = v
        elif flag in ("--label", "-l"):
            labels.append(value)
    rest = list(argv[i:])
    return {"image": rest[0] if rest else "", "name": name or uuid.uuid4().hex[:12], "ports": ports, "env": env,
            "labels": labels, "command": rest[1:]}


def _server_for(image: str, servers: Mapping[str, Sequence[str]]) -> list[str] | None:
    matches = [k for k in servers if image == k or image.startswith(k)]
    return list(servers[max(matches, key=len)]) if matches else None


def _run(argv: Sequence[str], cfg: Mapping[str, Any]) -> int:
    run = _parse_run(argv)
    image, name, ports = run["image"], run["name"], run["ports"]
    if not image:
        sys.stderr.write('"docker run" requires at least 1 argument.\n')
        return 125
    if any(image == f or image.startswith(f) for f in cfg["fail"]):
        sys.stderr.write(f"Unable to find image '{image}' locally\nError response from daemon: pull access denied for "
                         f"{image}, repository does not exist or may require 'docker login'\n")
        return 125
    state = Path(cfg["state"])
    if (state / f"{name}.pid").exists():
        sys.stderr.write(f'docker: Error response from daemon: Conflict. The container name "/{name}" is already in use.\n')
        return 125
    host_ports = list(ports.values())
    template = _server_for(image, cfg["servers"])
    if template is None:
        argv_ = [sys.executable, str(Path(__file__).resolve()), "serve", *map(str, host_ports)]
    else:
        fmt = {"name": name, "image": image, "port": host_ports[0] if host_ports else 0,
               **{f"port_{c}": h for c, h in ports.items()}}
        argv_ = [a.format(**fmt) for a in template]
    env = {**os.environ, **run["env"], "FAKE_DOCKER_IMAGE": image, "FAKE_DOCKER_COMMAND": json.dumps(run["command"]),
           "FAKE_DOCKER_PORTS": json.dumps({str(c): h for c, h in ports.items()})}
    with open(state / f"{name}.log", "ab") as err:
        try:
            p = subprocess.Popen(argv_, env=env, stdin=subprocess.DEVNULL, stdout=err, stderr=err,
                                 start_new_session=True)
        except OSError as e:
            sys.stderr.write(f"docker: Error response from daemon: failed to start {argv_[0]}: {e}\n")
            return 127
    (state / f"{name}.pid").write_text(str(p.pid))
    print(uuid.uuid4().hex + uuid.uuid4().hex)
    return 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a stand-in whose parent is the test process may be a zombie: reap it
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def _stop(state: Path, name: str) -> bool:
    pidfile = state / f"{name}.pid"
    if not pidfile.exists():
        return False
    pid = int(pidfile.read_text().strip() or 0)
    pidfile.unlink()
    if pid <= 0:
        return True
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return True
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    return True


def main(argv: Sequence[str], config: str) -> int:
    """The stand-in ``docker`` command: ``run``, ``rm``/``stop``/``kill``, ``ps``, ``info`` and ``version``."""
    cfg = json.loads(Path(config).read_text())
    with open(cfg["log"], "a") as f:
        f.write(json.dumps(list(argv)) + "\n")
    if not argv:
        return 0
    cmd, state = argv[0], Path(cfg["state"])
    if cmd in ("info", "version"):
        print("27.0.0-agentfixture-fake")
        return 0
    if cmd == "run":
        return _run(argv, cfg)
    if cmd in ("rm", "stop", "kill"):
        names = [a for a in argv[1:] if not a.startswith("-")]
        missing = [n for n in names if not _stop(state, n)]
        if missing and cmd != "rm":
            sys.stderr.write(f"Error response from daemon: No such container: {missing[0]}\n")
            return 1
        for n in names:
            print(n)
        return 0
    if cmd == "ps":
        for p in sorted(state.glob("*.pid")):
            print(p.stem)
        return 0
    if cmd == "exec":
        sys.stderr.write("agentfixture's fake docker can't run commands in a container (docker exec)\n")
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:  # the default stand-in: "200 {}" on every published port
        ports = [int(p) for p in sys.argv[2:]]
        for extra in ports[1:]:
            threading.Thread(target=serve, args=(_Anything, extra), daemon=True).start()
        if ports:
            serve(_Anything, ports[0])
        else:  # a container that publishes no port: just keep running
            signal.pause()
