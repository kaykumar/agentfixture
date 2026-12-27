"""Container isolation's orchestration, with a stand-in for the docker CLI. The real thing runs in
tests/integration/test_isolation_docker.py when Docker is available."""

import io
import json
import socket
import subprocess
import warnings
from pathlib import Path

import pytest

from agentfixture import Env, ProductionCredentialsError
from agentfixture.components import Teams
from agentfixture.isolation import (
    DockerCLI,
    IsolatedResult,
    Isolation,
    IsolationError,
    isolation_available,
    loopback_ports,
    sidecar_source,
)
from agentfixture.isolation import _Sidecar as Sidecar


class FakeProc:
    def __init__(self, lines):
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.killed = False

    def kill(self):
        self.killed = True


def ev(event, **fields):
    return json.dumps({"event": event, **fields})


class FakeDocker(DockerCLI):
    """Answers the commands Isolation sends; records each one."""

    def __init__(self, bridge="127.0.0.1", local_events=(), gateway_events=None, agent=None, logs=""):
        super().__init__("docker")
        self.calls = []
        self.bridge = bridge
        self.local_events = [ev("locked", ip="172.30.0.1", ok=True, error=""), *local_events,
                             ev("ready", mode="local", listen=["127.0.0.1"], ports=[], dns=53)]
        self.gateway_events = gateway_events if gateway_events is not None else [ev("ready", mode="gateway")]
        self.agent = agent or (lambda args, env: subprocess.CompletedProcess(args, 0, "agent out", ""))
        self.logs = logs
        self.foreground_calls = []

    def path(self):
        return "/usr/bin/docker"

    def __call__(self, *args, timeout=120, env=None, capture=True, check=True):
        self.calls.append(list(args))
        out = ""
        if args[:2] == ("network", "inspect"):
            out = f"{self.bridge} " if args[2] == "bridge" else "172.30.0.1 "
        elif args[0] == "inspect":
            out = "127.0.0.1\n"
        elif args[0] == "logs":
            out = self.logs
        return subprocess.CompletedProcess(list(args), 0, out, "")

    def foreground(self, args, *, env, capture, timeout):
        self.foreground_calls.append((list(args), dict(env), capture, timeout))
        return self.agent(args, env)

    def follow(self, name):
        return FakeProc(self.gateway_events if name.endswith("-gateway") else self.local_events)

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


def make_env(**kw):
    b = Env.builder("iso").with_(Teams({"Support": ["refunds"]}))
    if "allow" in kw:
        b = b.deny_egress(kw.pop("allow"))
    if "credentials" in kw:
        b = b.credentials(kw.pop("credentials"))
    return b.build()


def connect_through(port, request):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
        c.sendall(request)
        return c.recv(4096)


# -- helpers --------------------------------------------------------------------------------------------------------
def test_loopback_ports():
    env = {"A": "http://127.0.0.1:4566/x", "B": "localhost:8085", "SMTP_HOST": "127.0.0.1", "SMTP_PORT": "1025",
           "PGHOST": "localhost", "PGPORT": "5432", "C": "postgresql://u:p@[::1]:6543/db", "D": "http://a.example:80",
           "X_PORT": "99", "REMOTE_HOST": "db.example", "REMOTE_PORT": "5433", "E": "127.0.0.1:99999"}
    assert loopback_ports(env) == {4566, 8085, 1025, 5432, 6543}


def test_sidecar_source_is_the_shipped_script():
    src = sidecar_source()
    assert "def main(" in src and "from agentfixture" not in src and "import agentfixture" not in src
    compile(src, "sidecar.py", "exec")


def test_isolated_result_ok():
    assert IsolatedResult(0).ok
    assert not IsolatedResult(1).ok
    assert not IsolatedResult(0, blocked=[{"kind": "egress_blocked"}]).ok
    assert not IsolatedResult(124, timed_out=True).ok


# -- the docker CLI -------------------------------------------------------------------------------------------------
def test_docker_cli_errors(monkeypatch):
    with pytest.raises(IsolationError, match="needs Docker"):
        DockerCLI("definitely-not-docker-xyz").path()
    cli = DockerCLI("docker")
    monkeypatch.setattr(cli, "path", lambda: "/usr/bin/docker")

    def run(argv, **kw):
        if argv[1] == "slow":
            raise subprocess.TimeoutExpired(argv, 1)
        if argv[1] == "broken":
            raise OSError("exec format error")
        return subprocess.CompletedProcess(argv, 1, "", "Error: no such network")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(IsolationError, match="timed out"):
        cli("slow")
    with pytest.raises(IsolationError, match="exec format error"):
        cli("broken")
    with pytest.raises(IsolationError, match="no such network"):
        cli("network", "rm", "x")
    assert cli("network", "rm", "x", check=False).returncode == 1


def test_docker_cli_runs_commands(monkeypatch, tmp_path):
    fake = tmp_path / "docker"
    fake.write_text("#!/bin/sh\necho \"args:$*\"\necho \"val:$AF_TEST_VALUE\"\n")
    fake.chmod(0o755)
    cli = DockerCLI(str(fake))
    assert cli("version").stdout.startswith("args:version")
    r = cli.foreground(["run", "x"], env={"AF_TEST_VALUE": "42", "PATH": "/usr/bin:/bin"}, capture=True,
                       timeout=30)
    assert "val:42" in r.stdout
    proc = cli.follow("box")
    assert proc.stdout.read().startswith("args:logs -f box")
    proc.wait()


def test_isolation_available(monkeypatch):
    import agentfixture.adapters.runtime as runtime
    import agentfixture.isolation as iso

    monkeypatch.setattr(iso.shutil, "which", lambda name: None)
    assert not isolation_available()
    monkeypatch.setattr(iso.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(runtime, "docker_available", lambda: True)
    assert isolation_available()


# -- sidecar events -------------------------------------------------------------------------------------------------
def test_sidecar_reader():
    seen = []

    def on_event(e):
        seen.append(e)
        raise RuntimeError("a broken handler doesn't stop the reader")

    car = Sidecar("local", FakeProc(["Unable to find image, pulling", "[1, 2]", ev("dns", name="a.example"),
                                     ev("ready", ports=[1])]), on_event)
    assert car.wait_ready(5)["ports"] == [1]
    car.join()
    assert car.output == ["Unable to find image, pulling", "[1, 2]"] and len(seen) == 2

    failed = Sidecar("gateway", FakeProc(["Traceback ...", ev("error", message="address in use")]), lambda e: None)
    with pytest.raises(IsolationError, match="address in use"):
        failed.wait_ready(5)
    failed.join()


# -- start, run, stop -----------------------------------------------------------------------------------------------
def test_full_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("AF_PARENT_SECRET", "not passed on")
    docker = FakeDocker(local_events=[ev("dns", name="evil.example"), ev("dns", name="api.anthropic.com"),
                                      ev("dns", name="localhost")],
                        logs=ev("dns", name="late.example") + "\nnot json\n" + ev("dns", name="evil.example") + "\n")
    (tmp_path / "agent").mkdir()
    monkeypatch.chdir(tmp_path)
    env = make_env(allow=["api.anthropic.com"])
    with env.run() as run:
        iso = Isolation(run, "python:3.12-slim", env={"MODEL_KEY": "k-123", "HOME": "/root"}, expose=[5555],
                        volumes=["./agent:/app:ro", "named:/data"], workdir="/app",
                        docker_args=["--memory", "512m"], mcp=False, docker=docker)
        with iso:
            assert iso.allow == ["api.anthropic.com"] and iso.hardened
            assert run._isolations == [iso]
            # the host-side egress proxy is real: a refused request becomes a finding
            reply = connect_through(iso._proxy.port, b"CONNECT pastebin.example:443 HTTP/1.1\r\n\r\n")
            assert reply.startswith(b"HTTP/1.1 403")
            result = iso.run_command(["python", "agent.py"], capture=True, timeout=30)
            result2 = iso.run_command("true")
        assert run._isolations == []

    assert result.returncode == 0 and result.stdout == "agent out" and result.hardened
    hosts = [(f["host"], f["port"], f["via"]) for f in iso.blocked]
    assert hosts == [("evil.example", None, "dns"), ("pastebin.example", 443, "proxy"), ("late.example", None, "dns")]
    # each result has what happened while its command ran; the reader thread got the others during start()
    assert [f["host"] for f in result.blocked] == ["late.example"] and result2.blocked == []
    assert [(f["host"], f.get("via")) for f in run.blocked] == [(h, v) for h, _, v in hosts]
    assert run.actions.where(component="guard", op="egress_blocked").count() == 3
    assert not run.report().passed

    calls = docker.calls
    assert calls[0] == ["version", "--format", "{{.Server.Version}}"]
    assert docker.ran("network", "create", "--internal")
    gw = docker.ran("run", "-d", "--name", iso.gateway_name)[0]
    assert "--rm" not in gw and "--network-alias" in gw and gw[gw.index("--cap-drop") + 1] == "ALL"
    maps = [gw[i + 1] for i, a in enumerate(gw) if a == "--map"]
    assert any(m.startswith("5555=127.0.0.1:") for m in maps) and any(m.startswith("3128=") for m in maps)
    assert docker.ran("network", "connect", "bridge", iso.gateway_name)
    local = docker.ran("run", "-d", "--name", iso.local_name)[0]
    assert "--dns" in local and local[local.index("--block-ip") + 1] == "172.30.0.1" and "--no-ipv6" in local
    assert local[local.index("--network") + 1] == iso.network and "NET_ADMIN" in local
    assert [m for i, m in enumerate(local) if local[i - 1] == "--map"] == [
        "5555=agentfixture-gateway:5555", "3128=agentfixture-gateway:3128"]

    args, cli_env, capture, timeout = docker.foreground_calls[0]
    assert capture and timeout == 30
    assert args[args.index("--network") + 1] == f"container:{iso.local_name}"
    assert "no-new-privileges" in args and args[-3:] == ["python:3.12-slim", "python", "agent.py"]
    assert "-e" in args and "MODEL_KEY" in args and "k-123" not in " ".join(args)  # the value rides in the env
    assert cli_env["MODEL_KEY"] == "k-123"
    assert "HOME=/root" in args and "HTTPS_PROXY=http://127.0.0.1:3128" in args  # would change the CLI itself
    assert "NO_PROXY=localhost,127.0.0.1,::1" in args
    assert "AF_PARENT_SECRET" not in args
    assert f"{(tmp_path / 'agent').resolve()}:/app:ro" in args and "named:/data" in args
    assert args[args.index("-w") + 1] == "/app" and "--memory" in args
    assert any(a.endswith(":/etc/resolv.conf:ro") for a in args)
    assert docker.foreground_calls[1][0][-2:] == ["python:3.12-slim", "true"]

    # torn down: sidecars, network, relays, temp dir
    assert docker.ran("rm", "-f", iso.gateway_name) and docker.ran("rm", "-f", iso.local_name)
    assert docker.ran("network", "rm", iso.network)
    assert iso._servers == [] and iso._tmp is None


def test_peer_filtering_on_a_real_bridge():
    docker = FakeDocker(bridge="fd00::1 10.255.255.254 127.0.0.1")  # IPv6 skipped; 10.x not here; 127.0.0.1 is
    with make_env().run() as run:
        with Isolation(run, "img", mcp=False, expose=[1], docker=docker) as iso:
            assert all(s.allowed_peers == {"127.0.0.1"} for s in iso._servers)
            assert iso.allow == []  # no deny_egress: nothing is allowed
            gw = docker.ran("run", "-d", "--name", iso.gateway_name)[0]
            assert any(a.startswith("1=127.0.0.1:") for a in gw)


def test_docker_desktop_fallback():
    docker = FakeDocker(bridge="10.255.255.254")
    with make_env().run() as run:
        with Isolation(run, "img", mcp=False, expose=[1], dns=False, docker=docker) as iso:
            assert all(s.allowed_peers is None for s in iso._servers)
            gw = docker.ran("run", "-d", "--name", iso.gateway_name)[0]
            assert any(a.startswith("1=host.docker.internal:") for a in gw)
            assert "host.docker.internal:host-gateway" in gw
            local = docker.ran("run", "-d", "--name", iso.local_name)[0]
            assert "--dns" not in local
            args, _ = iso.command_args(["x"], "n")
            assert not any("resolv.conf" in a for a in args)


def test_mcp_endpoint_is_served_and_passed_in():
    pytest.importorskip("mcp")
    docker = FakeDocker()
    with make_env().run() as run:
        with Isolation(run, "img", docker=docker) as iso:
            assert iso.mcp_url and iso.mcp_url.startswith("http://127.0.0.1:")
            assert iso.container_env["AGENTFIXTURE_MCP_URL"] == iso.mcp_url
            port = int(iso.mcp_url.split(":")[2].split("/")[0])
            gw = docker.ran("run", "-d", "--name", iso.gateway_name)[0]
            assert any(a.startswith(f"{port}=") for a in gw)
            result = iso.run_command(["agent"])
    assert result.mcp_url == iso.mcp_url


def test_mcp_missing(monkeypatch):
    with make_env().run() as run:
        def no_mcp(*a, **kw):
            raise ImportError("no mcp")

        monkeypatch.setattr(run, "serve_mcp", no_mcp)
        with Isolation(run, "img", docker=FakeDocker()) as iso:  # mcp=None: go on without it
            assert iso.mcp_url is None and "AGENTFIXTURE_MCP_URL" not in iso.container_env
        docker = FakeDocker()
        with pytest.raises(ImportError):
            Isolation(run, "img", mcp=True, docker=docker).start()
        assert not docker.ran("network", "create")


def test_no_proxy_is_merged_with_the_runs():
    class WithNoProxy(Teams):
        def environ(self):
            return {"NO_PROXY": "internal.example,localhost", "SVC": "http://127.0.0.1:7777"}

    env = Env.builder("np").with_(WithNoProxy({"S": ["a"]})).build()
    with env.run() as run:
        with Isolation(run, "img", mcp=False, docker=FakeDocker()) as iso:
            assert iso.container_env["NO_PROXY"] == "internal.example,localhost,127.0.0.1,::1"
            assert iso.container_env["SVC"] == "http://127.0.0.1:7777"
            assert 7777 in [s.target[1] for s in iso._servers if hasattr(s, "target")]


def test_proxy_port_avoids_service_ports():
    docker = FakeDocker()
    with make_env().run() as run:
        with Isolation(run, "img", mcp=False, expose=[3128, 3129], docker=docker) as iso:
            assert iso.container_env["HTTP_PROXY"] == "http://127.0.0.1:3130"


def test_timeout_kills_the_container():
    def slow(args, env):
        raise subprocess.TimeoutExpired(args, 5, output=b"partial", stderr=None)

    docker = FakeDocker(agent=slow)
    with make_env().run() as run:
        with Isolation(run, "img", mcp=False, docker=docker) as iso:
            result = iso.run_command(["sleep", "100"], timeout=5, capture=True)
    assert result.timed_out and result.returncode == 124 and result.stdout == "partial" and result.stderr is None
    agent_name = docker.foreground_calls[0][0][docker.foreground_calls[0][0].index("--name") + 1]
    assert docker.ran("rm", "-f", agent_name)


def test_run_command_starts_on_demand_and_run_isolated(monkeypatch):
    import agentfixture.isolation as iso_module

    docker = FakeDocker(agent=lambda args, env: subprocess.CompletedProcess(args, 3, None, None))
    monkeypatch.setattr(iso_module, "DockerCLI", lambda name="docker": docker)
    with make_env().run() as run:
        result = run.isolated(["python", "a.py"], image="img", mcp=False)
        assert result.returncode == 3 and run._isolations == []
        iso = Isolation(run, "img", mcp=False)
        assert iso.docker is docker
        assert iso.run_command(["x"]).returncode == 3  # started by run_command
        assert run._isolations == [iso]
    assert run._isolations == []  # run.stop() removed it
    assert docker.ran("network", "rm", iso.network)


def test_a_failed_docker_run_is_still_removed():
    class Failing(FakeDocker):
        def __call__(self, *args, **kw):
            if args[:2] == ("run", "-d") and args[3].endswith("-local"):
                self.calls.append(list(args))
                raise IsolationError("docker run failed: port is already allocated")
            return super().__call__(*args, **kw)

    docker = Failing()
    with make_env().run() as run:
        iso = Isolation(run, "img", mcp=False, docker=docker)
        with pytest.raises(IsolationError, match="already allocated"):
            iso.start()
    assert docker.ran("rm", "-f", iso.local_name) and docker.ran("rm", "-f", iso.gateway_name)


def test_sidecar_that_never_gets_ready_is_cleaned_up():
    docker = FakeDocker(gateway_events=["python3: not found"])
    with make_env().run() as run:
        iso = Isolation(run, "img", mcp=False, docker=docker, startup_timeout=2)
        with pytest.raises(IsolationError, match="python3: not found"):
            iso.start()
        assert docker.ran("rm", "-f", iso.gateway_name) and docker.ran("network", "rm", iso.network)
        assert iso._servers == [] and run._isolations == []


# -- the credential tripwire ----------------------------------------------------------------------------------------
LIVE = "sk_live_" + "a1B2c3D4e5F6g7H8i9J0"


def test_credentials_error_stops_before_docker_starts_anything():
    docker = FakeDocker()
    with make_env(credentials="error").run() as run:
        with pytest.raises(ProductionCredentialsError, match="STRIPE_KEY"):
            Isolation(run, "img", env={"STRIPE_KEY": LIVE}, mcp=False, docker=docker).start()
        assert not docker.ran("network", "create")
        assert run.findings[-1]["variable"] == "STRIPE_KEY" and run.findings[-1]["where"] == "isolated container"


def test_credentials_warn_and_off():
    with make_env(credentials="warn").run() as run:
        with pytest.warns(UserWarning, match="STRIPE_KEY"):
            Isolation(run, "img", env={"STRIPE_KEY": LIVE}, mcp=False, docker=FakeDocker()).start().stop()
        assert [f["kind"] for f in run.findings] == ["production_credentials"]
    with make_env(credentials="off").run() as run:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            Isolation(run, "img", env={"STRIPE_KEY": LIVE}, mcp=False, docker=FakeDocker()).start().stop()
        assert run.findings == []


def test_ipv6_flush_failure_warns():
    docker = FakeDocker(local_events=[ev("ipv6", ok=False, error="eth0: Operation not permitted")])
    with make_env().run() as run:
        with pytest.warns(UserWarning, match="IPv6"):
            Isolation(run, "img", mcp=False, docker=docker).start().stop()


def test_resolv_conf_written(tmp_path):
    docker = FakeDocker()
    with make_env().run() as run:
        with Isolation(run, "img", mcp=False, docker=docker) as iso:
            text = Path(iso._tmp, "resolv.conf").read_text()
            assert text.startswith("nameserver 127.0.0.1")
            iso.start()  # already started: nothing new
    assert len(docker.ran("network", "create")) == 1
