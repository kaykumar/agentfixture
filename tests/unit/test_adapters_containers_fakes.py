"""Stand-ins used by the Postgres, Mailpit and Backlot adapter tests (this module has no tests of its own).

* ``make_docker(tmp_path)`` writes a ``docker`` executable that runs no containers: ``docker run`` starts
  a real local server on the published host port instead. Postgres images get a real ``postgres``
  (from the machine's PostgreSQL binaries), Mailpit images the virtual Mailpit below, Backlot images
  the virtual Backlot below.
* Run as a script, this file is a small Mailpit (``mailpit --smtp H:P --listen H:P``: SMTP plus the
  subset of Mailpit's REST API the adapter uses) or a small Backlot (``backlot import|serve``: the
  ``/_meta`` endpoints plus a few Slack, GitHub and Linear routes), with the same command lines and
  answers as the real programs, checked against Mailpit v1.35.1 and Backlot v0.1.3.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import pathlib
import shutil
import signal
import socketserver
import stat
import sys
import textwrap
import threading
import time
import urllib.parse
import uuid
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LISTEN = str(pathlib.Path(__file__).resolve().parents[1] / "listen_http.py")  # a small HTTP server; see tests/listen_http.py

HERE = Path(__file__).resolve()


# --------------------------------------------------------------------------- helpers for tests

def pg_bin_dir() -> str | None:
    """A directory holding PostgreSQL's ``initdb`` and ``postgres``, if this machine has them."""
    found = shutil.which("initdb")
    if found and shutil.which("postgres"):
        return str(Path(found).parent)
    patterns = ["/usr/lib/postgresql/*/bin", "/opt/homebrew/opt/postgresql@*/bin", "/usr/local/opt/postgresql@*/bin",
                "/Applications/Postgres.app/Contents/Versions/*/bin"]
    for pattern in patterns:
        for d in sorted(glob.glob(pattern), reverse=True):
            if os.path.exists(os.path.join(d, "initdb")) and os.path.exists(os.path.join(d, "postgres")):
                return d
    return None


def fake_cmd(kind: str) -> list[str]:
    """The command line of the virtual ``mailpit`` or ``backlot`` in this file."""
    return [sys.executable, str(HERE), kind]


def make_docker(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in ``docker`` CLI. Returns (script, log of every command line it got)."""
    log = tmp_path / "docker.log"
    script = tmp_path / "docker"
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import sys
        sys.path.insert(0, {str(HERE.parent)!r})
        from test_adapters_containers_fakes import docker_main
        sys.exit(docker_main(sys.argv[1:], {str(tmp_path)!r}, {str(log)!r}))
    """))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, log


def _parse_run(args: list[str]) -> tuple[str, dict[int, int], dict[str, str], list[str]]:
    name, ports, env, i = "", {}, {}, 1
    while i < len(args):
        a = args[i]
        if a in ("-d", "--rm"):
            i += 1
        elif a in ("--name", "--label", "-p", "-e"):
            v = args[i + 1]
            if a == "--name":
                name = v
            elif a == "-p":
                _, host, cport = v.split(":")
                ports[int(cport)] = int(host)
            elif a == "-e":
                k, _, val = v.partition("=")
                env[k] = val
            i += 2
        else:
            break
    return name, ports, env, [*args[i:], f"--af-name={name}"]


def docker_main(args: list[str], root: str, log: str) -> int:
    import subprocess

    with open(log, "a") as f:
        f.write(json.dumps(args) + "\n")
    cmd = args[0]
    if cmd == "info":
        print("27.0")
        return 0
    if cmd == "rm":
        pidfile = Path(root, f"pids-{args[-1]}")
        if pidfile.exists():
            for line in pidfile.read_text().split():
                sig, pid = line.split(":")
                _terminate(int(pid), int(sig))
            pidfile.unlink()
        return 0
    if cmd != "run":
        return 0
    name, ports, env, rest = _parse_run(args)
    image, command = rest[0], rest[1:-1]
    if "fail/" in image:
        sys.stderr.write("pull access denied")
        return 1
    if image.startswith("postgres"):
        bindir = pg_bin_dir()
        data = Path(root, f"pg-{name}")
        user = env.get("POSTGRES_USER", "postgres")
        subprocess.run([f"{bindir}/initdb", "-D", str(data), "-U", user, "--auth=trust", "-E", "UTF8"],
                       check=True, capture_output=True)
        argv = [f"{bindir}/postgres", "-D", str(data), "-p", str(ports[5432]), "-c", "unix_socket_directories=",
                "-c", "listen_addresses=127.0.0.1", *command]
        stop_sig = signal.SIGINT  # Postgres' "fast shutdown"
    elif "mailpit" in image:
        argv = [*fake_cmd("mailpit"), "--smtp", f"127.0.0.1:{ports[1025]}", "--listen", f"127.0.0.1:{ports[8025]}"]
        stop_sig = signal.SIGTERM
    elif "backlot" in image:
        argv = [*fake_cmd("backlot"), "container", str(ports[8000]), json.dumps(command)]
        stop_sig = signal.SIGTERM
    else:
        argv = [sys.executable, LISTEN, str(next(iter(ports.values())))]
        stop_sig = signal.SIGTERM
    p = subprocess.Popen(argv, env={**os.environ, **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    with open(Path(root, f"pids-{name}"), "a") as f:
        f.write(f"{int(stop_sig)}:{p.pid}\n")
    print(uuid.uuid4().hex)
    return 0


def _terminate(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _arg(argv: list[str], flag: str, default: str | None = None) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else default


def _hostport(v: str) -> tuple[str, int]:
    host, _, port = v.rpartition(":")
    return host, int(port)


def _wait_for_term() -> None:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    while not stop.is_set():
        stop.wait(0.2)


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, *a: object) -> None:
        pass

    def send_json(self, code: int, data: object) -> None:
        body = json.dumps(data).encode() if not isinstance(data, str) else data.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json" if not isinstance(data, str) else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""


# --------------------------------------------------------------------------- virtual Mailpit

def mailpit_main(argv: list[str]) -> int:
    messages: list[dict] = []  # oldest first
    lock = threading.Lock()
    never_ready = "--never-ready" in argv

    def addr_list(values: list[str]) -> list[dict]:
        return [{"Name": n, "Address": a} for n, a in getaddresses(values) if a]

    def store(raw: bytes, env_from: str, rcpts: list[str]) -> None:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        to, cc = addr_list(msg.get_all("To", [])), addr_list(msg.get_all("Cc", []))
        listed = {a["Address"].lower() for a in to + cc}
        part = msg.get_body(("plain",)) if msg.is_multipart() else msg
        headers: dict[str, list[str]] = {}
        for k, v in msg.items():
            headers.setdefault(k.title() if k.lower() != "message-id" else "Message-Id", []).append(str(v))
        mid = str(msg.get("Message-ID") or "").strip().strip("<>") or f"{uuid.uuid4().hex[:22]}@mailpit"
        with lock:
            messages.append({
                "ID": uuid.uuid4().hex[:22], "MessageID": mid,
                "From": (addr_list(msg.get_all("From", [])) or [{"Name": "", "Address": ""}])[0],
                "To": to, "Cc": cc, "Bcc": [{"Name": "", "Address": r} for r in rcpts if r.lower() not in listed],
                "Subject": str(msg.get("Subject") or ""), "Created": datetime.now().astimezone().isoformat(),
                "Text": part.get_content() if part is not None else "", "Headers": headers, "Read": False,
            })

    class SMTP(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.wfile.write(b"220 virtual-mailpit ESMTP\r\n")
            env_from, rcpts = "", []
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                cmd = line.decode(errors="replace").strip()
                up = cmd.upper()
                if up.startswith("EHLO"):
                    self.wfile.write(b"250-virtual-mailpit\r\n250 8BITMIME\r\n")
                elif up.startswith("HELO") or up.startswith("NOOP"):
                    self.wfile.write(b"250 OK\r\n")
                elif up.startswith("MAIL FROM:"):
                    env_from, rcpts = cmd[10:].strip().strip("<>").split(" ")[0], []
                    self.wfile.write(b"250 OK\r\n")
                elif up.startswith("RCPT TO:"):
                    rcpts.append(cmd[8:].strip().strip("<>"))
                    self.wfile.write(b"250 OK\r\n")
                elif up == "DATA":
                    self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    chunks = []
                    while True:
                        d = self.rfile.readline()
                        if d in (b".\r\n", b".\n", b""):
                            break
                        chunks.append(d[1:] if d.startswith(b"..") else d)
                    store(b"".join(chunks), env_from, rcpts)
                    self.wfile.write(b"250 OK queued\r\n")
                elif up == "RSET":
                    env_from, rcpts = "", []
                    self.wfile.write(b"250 OK\r\n")
                elif up == "QUIT":
                    self.wfile.write(b"221 Bye\r\n")
                    return
                else:
                    self.wfile.write(b"500 Unknown command\r\n")

    def summary(m: dict) -> dict:
        return {k: m[k] for k in ("ID", "MessageID", "From", "To", "Cc", "Bcc", "Subject", "Created", "Read")} | {
            "Snippet": m["Text"][:250]}

    class API(_Quiet):
        def do_GET(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(url.query)
            parts = url.path.strip("/").split("/")
            if url.path in ("/readyz", "/livez"):
                self.send_json(503 if never_ready else 200, "")
            elif url.path == "/api/v1/messages":
                start, limit = int(q.get("start", ["0"])[0]), int(q.get("limit", ["50"])[0])
                with lock:
                    newest = list(reversed(messages))
                page = newest[start:start + limit]
                self.send_json(200, {"total": len(newest), "count": len(page), "start": start,
                                     "messages": [summary(m) for m in page]})
            elif parts[:3] == ["api", "v1", "message"] and len(parts) in (4, 5):
                with lock:
                    m = next((x for x in messages if x["ID"] == parts[3]), None)
                if m is None:
                    self.send_json(404, "message not found")
                elif len(parts) == 5 and parts[4] == "headers":
                    self.send_json(200, m["Headers"])
                else:
                    m["Read"] = True
                    self.send_json(200, {k: v for k, v in m.items() if k != "Headers"})
            elif url.path == "/api/v1/boom":
                self.send_json(500, "internal error")
            else:
                self.send_json(404, "not found")

        def do_DELETE(self) -> None:
            if self.path != "/api/v1/messages":
                return self.send_json(404, "not found")
            raw = self.body()
            ids = set(json.loads(raw).get("IDs") or []) if raw else None
            with lock:
                messages[:] = [m for m in messages if ids is not None and m["ID"] not in ids]
            self.send_json(200, "ok")

    smtp = socketserver.ThreadingTCPServer(_hostport(_arg(argv, "--smtp", "127.0.0.1:1025")), SMTP)
    http = ThreadingHTTPServer(_hostport(_arg(argv, "--listen", "127.0.0.1:8025")), API)
    for server in (smtp, http):
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
    _wait_for_term()
    smtp.shutdown()
    http.shutdown()
    return 0


# --------------------------------------------------------------------------- virtual Backlot

BUNDLED = [
    {"source_type": "slack", "channel": "general", "author_email": "ava@acme.test", "created": "2026-02-10T18:00:00Z",
     "content": "Welcome to general"},
    {"source_type": "slack", "channel": "incidents", "author_email": "bob@acme.test", "created": "2026-02-10T18:01:00Z",
     "content": "Anyone seeing 502s?"},
]


def backlot_import(argv: list[str]) -> int:
    data_dir = Path(_arg(argv, "--data-dir", "./data"))
    if os.environ.get("FAKE_BACKLOT_LOG"):
        with open(os.environ["FAKE_BACKLOT_LOG"], "a") as f:
            f.write("import\n")
    if "--bundled" in argv:
        records = BUNDLED
    else:
        source = Path(argv[0])
        records = [json.loads(line) for line in source.read_text().splitlines() if line.strip()]
    for r in records:
        if "source_type" not in r:
            sys.stderr.write(f"invalid record: {r} has no source_type\n")
            return 2
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "db.sqlite").write_text(json.dumps(records))
    return 0


def backlot_serve(argv: list[str], records: list[dict] | None = None, port: int | None = None) -> int:
    if "--disable-telemetry" not in argv or os.environ.get("DO_NOT_TRACK") != "1":
        sys.stderr.write("telemetry would be on\n")
        return 3
    if records is None:
        records = json.loads((Path(_arg(argv, "--data-dir", "./data")) / "db.sqlite").read_text())
    admin = os.environ.get("BACKLOT_ADMIN_TOKEN", "admin-service-token")
    broken = os.environ.get("FAKE_BACKLOT_BROKEN") == "1"
    emails = sorted({r["author_email"] for r in records})
    users = [{"email": e, "name": e.split("@")[0].title(), "groups": ["everyone"],
              "token": "usr-" + hashlib.sha256(e.encode()).hexdigest()[:20]} for e in emails]
    tokens = {u["token"]: u["email"] for u in users} | {admin: "service-account"}
    overlay: dict[str, list] = {"slack_messages": [], "slack_acl": [], "slack_patch": []}
    lock = threading.Lock()

    class API(_Quiet):
        def who(self, bare: bool = False) -> str | None:
            h = self.headers.get("Authorization", "")
            if bare:
                return tokens.get(h) if not h.startswith("Bearer ") else None
            return tokens.get(h[7:]) if h.startswith("Bearer ") else None

        def params(self) -> dict:
            raw = self.body().decode()
            if self.headers.get("Content-Type", "").startswith("application/json"):
                return json.loads(raw or "{}")
            q = urllib.parse.parse_qs(raw or urllib.parse.urlsplit(self.path).query)
            return {k: v[0] for k, v in q.items()}

        def route(self, method: str) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if broken and path.startswith("/_meta"):
                return self.send_json(500, {"detail": "broken"})
            if path == "/health":
                return self.send_json(200, {"status": "ok", "documents": len(records)})
            if path == "/_meta/users" and method == "GET":
                return self.send_json(200, {"org": "acme", "admin_token": admin, "count": len(users), "users": users})
            if path == "/_meta/overlay" and method == "GET":
                with lock:
                    return self.send_json(200, overlay)
            if path == "/_meta/overlay/reset" and method == "POST":
                if self.who() != "service-account":
                    return self.send_json(403, {"detail": "admin token required"})
                with lock:
                    for rows in overlay.values():
                        rows.clear()
                return self.send_json(200, {"ok": True})
            if path.startswith("/slack/api/"):
                user = self.who()
                p = self.params()
                if user is None:
                    return self.send_json(200, {"ok": False, "error": "invalid_auth"})
                if path.endswith("/chat.postMessage"):
                    if not p.get("channel") or not p.get("text"):
                        return self.send_json(200, {"ok": False, "error": "no_text"})
                    ts = f"{time.time():.6f}"
                    with lock:
                        overlay["slack_messages"].append({"channel": p["channel"], "ts": ts, "author_email": user,
                                                          "content": p["text"]})
                        overlay["slack_acl"].append({"channel": p["channel"], "ts": ts, "principal_type": "org"})
                    return self.send_json(200, {"ok": True, "channel": p["channel"], "ts": ts})
                if path.endswith("/conversations.history"):
                    with lock:
                        msgs = [{"text": r["content"], "user": r["author_email"]} for r in records
                                if r.get("channel") == p.get("channel")]
                        msgs += [{"text": r["content"], "user": r["author_email"]} for r in overlay["slack_messages"]
                                 if r["channel"] == p.get("channel")]
                    return self.send_json(200, {"ok": True, "messages": list(reversed(msgs))})
            if path == "/github/user" and method == "GET":
                user = self.who()
                if user is None:
                    return self.send_json(401, {"message": "Requires authentication"})
                return self.send_json(200, {"login": user.split("@")[0]})
            if path == "/linear/graphql" and method == "POST":
                user = self.who(bare=True)
                if user is None:
                    return self.send_json(400, {"errors": [{"message": "Bearer tokens are not accepted"}]})
                return self.send_json(200, {"data": {"viewer": {"name": user}}})
            self.send_json(404, {"detail": "Not Found"})

        def do_GET(self) -> None:
            self.route("GET")

        def do_POST(self) -> None:
            self.route("POST")

    address = ("127.0.0.1", port) if port else (_arg(argv, "--host", "127.0.0.1"), int(_arg(argv, "--port", "8000")))
    http = ThreadingHTTPServer(address, API)
    http.daemon_threads = True
    threading.Thread(target=http.serve_forever, daemon=True).start()
    _wait_for_term()
    http.shutdown()
    return 0


def backlot_main(argv: list[str]) -> int:
    if argv[0] == "import":
        return backlot_import(argv[1:])
    if argv[0] == "serve":
        return backlot_serve(argv[1:])
    if argv[0] == "container":  # what the stand-in docker runs for a Backlot image: the image's own `serve`
        port, command = argv[1], json.loads(argv[2])
        text = os.environ.get("AF_BACKLOT_CORPUS")
        records = [json.loads(x) for x in text.splitlines() if x.strip()] if text else BUNDLED
        serve = command[2] if command[:2] == ["sh", "-c"] else " ".join(command)
        return backlot_serve(serve.split(), records, port=int(port))
    return 2


if __name__ == "__main__":
    import http.server as _hs
    import socketserver as _ss

    def _bind_without_dns(self):  # skip HTTPServer's reverse DNS lookup, slow on macOS CI (see conftest.py)
        _ss.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]

    _hs.HTTPServer.server_bind = _bind_without_dns
    kind, rest = sys.argv[1], sys.argv[2:]
    sys.exit(mailpit_main(rest) if kind == "mailpit" else backlot_main(rest))
