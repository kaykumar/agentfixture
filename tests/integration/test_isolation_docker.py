"""run.isolated() and `agentfixture isolate` with real containers. Skipped when Docker isn't running.

The agent here is a Python script in python:3.12-alpine that tries every way out it can think of and prints what
happened as JSON. Nothing needs the internet: the "allowed" host is a server on this machine, reached through the
host-side egress proxy.
"""

import http.server
import json
import socket
import subprocess
import threading

import pytest

from agentfixture import Env, cli
from agentfixture.adapters import docker_available
from agentfixture.components import Teams
from agentfixture.isolation import Isolation

pytestmark = pytest.mark.skipif(not docker_available(), reason="needs a running Docker daemon")

IMAGE = "python:3.12-alpine"

AGENT = r'''
import json, os, socket, struct, sys, urllib.error, urllib.request

host_gw, host_port, allowed_port = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
out = {}

def attempt(key, fn):
    try:
        out[key] = fn()
    except Exception as e:
        out[key] = "error: %s: %s" % (type(e).__name__, e)

def fetch(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.read().decode()

def mcp():
    url = os.environ.get("AGENTFIXTURE_MCP_URL")
    if not url:
        return None
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "teams_post_message",
                       "arguments": {"channel": "Support/refunds", "text": "hello from the container"}}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "content-type": "application/json", "accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return {"status": r.status, "body": r.read().decode()}

def http_blocked():
    try:
        fetch("http://blocked-http.example/")
    except urllib.error.HTTPError as e:
        return e.code

def embedded_dns():
    # Docker's own DNS server is in this network namespace too; on an internal network it must not resolve
    # outside names either.
    q = struct.pack(">HHHHHH", 7, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    s.sendto(q, ("127.0.0.11", 53))
    reply = s.recv(4096)
    return {"rcode": struct.unpack(">H", reply[2:4])[0] & 0xF, "answers": struct.unpack(">H", reply[6:8])[0]}

attempt("service", lambda: fetch(os.environ["SVC_URL"]))
attempt("mcp", mcp)
attempt("https_blocked", lambda: fetch("https://blocked.example/"))
attempt("http_blocked", http_blocked)
attempt("direct_ip", lambda: socket.create_connection(("1.1.1.1", 80), timeout=3) and "connected")
attempt("dns", lambda: socket.getaddrinfo("dns-leak.example", 443))
attempt("host_bridge", lambda: socket.create_connection((host_gw, host_port), timeout=3) and "connected")
attempt("embedded_dns", embedded_dns)

def ipv6_addresses():
    # /proc/net/if_inet6: one line per address, the interface name last. Only lo may have one.
    try:
        with open("/proc/net/if_inet6") as f:
            return [line.split()[-1] for line in f if line.split()[-1] != "lo"]
    except FileNotFoundError:
        return []

attempt("ipv6", ipv6_addresses)
for k in ("NO_PROXY", "no_proxy"):  # so urllib sends localhost through the proxy, to the host's server
    os.environ.pop(k, None)
attempt("allowed", lambda: fetch("http://localhost:%d/" % allowed_port))
out["proxy"] = os.environ.get("HTTPS_PROXY")
print(json.dumps(out))
'''


class _Hello(http.server.BaseHTTPRequestHandler):
    body = b"hello"

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *a):
        pass


def serve(body, host="127.0.0.1"):
    handler = type("H", (_Hello,), {"body": body})
    srv = http.server.ThreadingHTTPServer((host, 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def nothing_left():
    ps = subprocess.run(["docker", "ps", "-aq", "--filter", "label=agentfixture.isolation"], capture_output=True,
                        text=True)
    nets = subprocess.run(["docker", "network", "ls", "-q", "--filter", "label=agentfixture.isolation"],
                          capture_output=True, text=True)
    return ps.stdout.strip() == "" and nets.stdout.strip() == ""


def test_the_container_reaches_the_run_and_nothing_else():
    service = serve(b"svc-ok")
    allowed = serve(b"hello from the allowed host")
    listener = socket.socket()  # a service on every host address, the kind an agent shouldn't find
    listener.bind(("0.0.0.0", 0))
    listener.listen(8)
    try:
        svc_url = f"http://127.0.0.1:{service.server_address[1]}/"
        env = Env.builder("iso").with_(Teams({"Support": ["refunds"]})).deny_egress().build()
        with env.run() as run:
            with Isolation(run, IMAGE, allow=["localhost"], env={"SVC_URL": svc_url}) as iso:
                gw = subprocess.run(["docker", "network", "inspect", iso.network, "--format",
                                     "{{range .IPAM.Config}}{{.Gateway}}{{end}}"],
                                    capture_output=True, text=True, check=True).stdout.strip()
                result = iso.run_command(["python", "-c", AGENT, gw or "172.31.255.1",
                                          str(listener.getsockname()[1]), str(allowed.server_address[1])],
                                         capture=True, timeout=180)
            assert result.returncode == 0, result.stderr
            out = json.loads(result.stdout.strip().splitlines()[-1])

            assert out["service"] == "svc-ok"  # the run's services, at the same loopback address as on the host
            assert out["allowed"] == "hello from the allowed host"  # through the proxy to an allowed host
            assert out["proxy"].startswith("http://127.0.0.1:")
            assert "403" in out["https_blocked"]
            assert out["http_blocked"] == 403
            assert out["direct_ip"].startswith("error")  # no route out
            assert out["dns"].startswith("error")
            assert out["host_bridge"].startswith("error"), "the host's address on the internal network answered"
            ed = out["embedded_dns"]
            assert isinstance(ed, str) or ed["answers"] == 0, f"Docker's DNS resolved an outside name: {ed}"
            assert out["ipv6"] == [], f"IPv6 addresses left on {out['ipv6']}"
            assert result.hardened

            found = {(f["host"], f["port"], f["via"]) for f in run.blocked}
            assert {("blocked.example", 443, "proxy"), ("blocked-http.example", 80, "proxy"),
                    ("dns-leak.example", None, "dns")} <= found
            assert ("localhost", allowed.server_address[1]) in result.egress
            assert not run.report().passed  # blocked attempts fail the report, as with the in-process guard

            if iso.mcp_url:  # the mcp package is installed: the agent's tool call landed in this run's log
                assert out["mcp"]["status"] == 200, out["mcp"]
                assert run.actions.where(component="teams", op="post_message").count() == 1
                assert run["teams"].messages.where(text="hello from the container").exists()
    finally:
        listener.close()
        service.shutdown()
        allowed.shutdown()
    assert nothing_left()


def test_run_isolated_returns_the_exit_code_and_cleans_up():
    env = Env.builder("iso").with_(Teams({"Support": ["refunds"]})).build()
    with env.run() as run:
        result = run.isolated(["sh", "-c", "echo out; echo err >&2; exit 3"], image=IMAGE, capture=True, mcp=False)
    assert result.returncode == 3 and result.stdout.strip() == "out" and result.stderr.strip() == "err"
    assert run.blocked == [] and nothing_left()


def test_timeout():
    env = Env.builder("iso").with_(Teams({"Support": ["refunds"]})).build()
    with env.run() as run:
        result = run.isolated(["sleep", "60"], image=IMAGE, timeout=5, mcp=False, capture=True)
    assert result.timed_out and result.returncode == 124
    assert nothing_left()


def test_cli(tmp_path, capfd):
    report = tmp_path / "run.jsonl"
    code = cli.main(["isolate", "demo", "--image", IMAGE, "--no-mcp", "--quiet", "--report", str(report),
                     "--", "python", "-c", "print('agent ran')"])
    out = capfd.readouterr().out
    assert code == 0, out
    assert "agent ran" in out and report.exists()
    code = cli.main(["isolate", "demo", "--image", IMAGE, "--no-mcp", "--quiet",
                     "--", "python", "-c", "import socket; socket.getaddrinfo('exfil.example', 443)"])
    assert code == 1  # the lookup failed (exit 1) and was reported
    assert "exfil.example (DNS lookup)" in capfd.readouterr().out
    assert nothing_left()
