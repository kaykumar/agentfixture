"""The Postgres and SMTP recording proxies against fake servers."""

from __future__ import annotations

import os
import smtplib
import socket
import tempfile
import threading
import time
from email.message import EmailMessage

import pytest
from test_recorder_http import Sink, Upstream, recv_all

from agentfixture.recorder import pg
from agentfixture.recorder._net import Reader, close
from agentfixture.recorder.pg import Messages, PostgresProxy, mutating_tag
from agentfixture.recorder.smtp import SMTPProxy, _subject


def dead_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# -- Postgres ----------------------------------------------------------------------------------------------------------

def msg(kind: bytes, payload: bytes = b"") -> bytes:
    return kind + (len(payload) + 4).to_bytes(4, "big") + payload


def cstr(s: str) -> bytes:
    return s.encode() + b"\0"


def startup(**params) -> bytes:
    body = (196608).to_bytes(4, "big") + b"".join(cstr(k) + cstr(v) for k, v in params.items()) + b"\0"
    return (len(body) + 4).to_bytes(4, "big") + body


def answer(sql: str) -> bytes:
    """What the fake server says for one statement (no ReadyForQuery)."""
    sql = sql.strip()
    if "boom" in sql:
        return msg(b"E", b"SERROR\0C42P01\0Mrelation \"boom\" does not exist\0\0")
    if "nomessage" in sql:
        return msg(b"E", b"SERROR\0\0")
    if sql.upper().startswith("SELECT"):
        return msg(b"T", b"\0\0") + msg(b"D", b"\0\0") * 2 + msg(b"C", cstr("SELECT 2"))
    if sql.upper().startswith("INSERT"):
        return msg(b"C", cstr("INSERT 0 3"))
    if sql.upper().startswith("UPDATE"):
        return msg(b"C", cstr("UPDATE 0"))
    if sql.upper().startswith("COPY"):
        return msg(b"C", cstr("COPY 1"))
    return msg(b"C", cstr(sql.split()[0].upper() if sql.strip() else "EMPTY"))


def fake_postgres(seen: list):
    def handler(sock, r):
        head = r.read_exact(8)
        length, code = int.from_bytes(head[:4], "big"), int.from_bytes(head[4:], "big")
        rest = r.read_exact(length - 8)
        seen.append((code, rest))
        if code != 196608:
            return
        sock.sendall(msg(b"R", b"\0\0\0\3"))  # cleartext password, please
        m = r.read_exact(5)
        seen.append(("password", r.read_exact(int.from_bytes(m[1:], "big") - 4)))
        sock.sendall(msg(b"R", b"\0\0\0\0") + msg(b"S", cstr("server_version") + cstr("16")) + msg(b"Z", b"I"))
        statements: dict[str, str] = {}
        portals: dict[str, str] = {}
        out = bytearray()
        failed = False
        while True:
            m = r.read_exact(5)
            if m is None:
                return
            kind, n = m[:1], int.from_bytes(m[1:], "big") - 4
            data = r.read_exact(n) if n else b""
            if kind == b"Q":
                sql = data[:-1].decode()
                sock.sendall(b"".join(answer(s) for s in sql.split(";") if s.strip()) + msg(b"Z", b"I"))
            elif kind == b"P":
                name, _, rest = data.partition(b"\0")
                statements[name.decode()] = rest.partition(b"\0")[0].decode()
                out += msg(b"1")
            elif kind == b"B":
                portal, _, rest = data.partition(b"\0")
                portals[portal.decode()] = statements.get(rest.partition(b"\0")[0].decode(), "")
                out += msg(b"2")
            elif kind == b"E" and not failed:
                a = answer(portals.get(data.partition(b"\0")[0].decode(), ""))
                failed = a.startswith(b"E")
                out += a
            elif kind == b"S":
                sock.sendall(bytes(out) + msg(b"Z", b"I"))
                out.clear()
                failed = False
            elif kind == b"X":
                return

    return Upstream(handler)


@pytest.fixture
def pgproxy():
    seen: list = []
    up = fake_postgres(seen)
    sink = Sink()
    proxy = PostgresProxy(("127.0.0.1", up.port), sink).start()
    yield proxy, sink, seen, up
    proxy.stop()
    up.close()


def connect_pg(proxy, ssl=True, **params):
    s = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
    r = Reader(s)
    if ssl:
        s.sendall((8).to_bytes(4, "big") + (80877103).to_bytes(4, "big"))
        assert r.read_exact(1) == b"N"
        s.sendall((8).to_bytes(4, "big") + (80877104).to_bytes(4, "big"))
        assert r.read_exact(1) == b"N"
    s.sendall(startup(**params))
    assert r.read_exact(9) == msg(b"R", b"\0\0\0\3")
    s.sendall(msg(b"p", cstr("hunter2")))
    until_ready(r)
    return s, r


def until_ready(r: Reader) -> list[bytes]:
    got = []
    while True:
        head = r.read_exact(5)
        assert head is not None
        r.read_exact(int.from_bytes(head[1:], "big") - 4)
        got.append(head[:1])
        if head[:1] == b"Z":
            return got


def test_simple_queries(pgproxy):
    proxy, sink, seen, _ = pgproxy
    s, r = connect_pg(proxy, user="agent", database="shop", application_name="t")
    for sql in ("SELECT * FROM customers", "INSERT INTO t VALUES (1); UPDATE t SET a = 1 WHERE false",
                "SELECT * FROM boom", "ALTER ROLE agent PASSWORD 'p@ss''word'", "  ", "SELECT nomessage"):
        s.sendall(msg(b"Q", cstr(sql)))
        until_ready(r)
    s.sendall(msg(b"Q", cstr("SELECT " + "x, " * 1500 + "1")))
    until_ready(r)
    s.sendall(msg(b"X"))
    s.close()
    sink.wait(7)
    sel, multi, err, alter, empty, nomsg, long = sink
    assert (sel.service, sel.operation, sel.mutating, sel.error) == ("postgres", "SELECT", False, None)
    assert sel.args == {"sql": "SELECT * FROM customers", "protocol": "simple", "database": "shop", "user": "agent"}
    assert sel.result["rows"] == 2 and sel.result["commands"] == ["SELECT 2"]
    assert multi.operation == "INSERT" and multi.mutating and multi.result["commands"] == ["INSERT 0 3", "UPDATE 0"]
    assert err.error == 'SQLSTATE 42P01: relation "boom" does not exist' or err.error.startswith("42P01")
    assert not err.mutating
    assert alter.args["sql"] == "ALTER ROLE agent PASSWORD '***'" and alter.operation == "ALTER" and alter.mutating
    assert empty.operation == "QUERY"
    assert nomsg.error == "error"
    assert len(long.args["sql"]) == 2000 and long.args["sql"].endswith("…")
    assert "hunter2" not in str([c.args for c in sink]) and ("password", cstr("hunter2")) in seen
    assert seen[0][0] == 196608 and b"agent" in seen[0][1]  # the startup message reached the server untouched


def test_extended_protocol_named_unnamed_and_pipelined(pgproxy):
    proxy, sink, _, _ = pgproxy
    s, r = connect_pg(proxy, ssl=False, user="agent")
    s.sendall(msg(b"P", cstr("s1") + cstr("UPDATE t SET a = $1") + b"\0\0") + msg(b"B", cstr("") + cstr("s1") + b"\0" * 6)
              + msg(b"D", b"P\0") + msg(b"E", cstr("") + b"\0\0\0\0") + msg(b"S"))
    until_ready(r)
    # two round trips in one write; the second fails half way
    s.sendall(msg(b"P", cstr("") + cstr("INSERT INTO t VALUES ($1)") + b"\0\0") + msg(b"B", cstr("p") + cstr("") + b"\0" * 6)
              + msg(b"E", cstr("p") + b"\0\0\0\0") + msg(b"C", b"P" + cstr("p")) + msg(b"S")
              + msg(b"P", cstr("") + cstr("SELECT boom") + b"\0\0") + msg(b"B", cstr("") + cstr("") + b"\0" * 6)
              + msg(b"E", cstr("") + b"\0\0\0\0") + msg(b"S"))
    until_ready(r)
    until_ready(r)
    s.sendall(msg(b"C", b"S" + cstr("s1")) + msg(b"S"))  # closing a statement isn't a statement
    until_ready(r)
    s.sendall(msg(b"P", cstr("") + cstr("COPY t FROM STDIN") + b"\0\0") + msg(b"B", cstr("") + cstr("") + b"\0" * 6)
              + msg(b"E", cstr("") + b"\0\0\0\0") + msg(b"S"))
    until_ready(r)
    s.close()
    sink.wait(4)
    upd, ins, bad, copy = sink
    assert upd.operation == "UPDATE" and not upd.mutating and upd.args["protocol"] == "extended"
    assert upd.args["database"] == "agent"  # libpq's default database is the user name
    assert ins.operation == "INSERT" and ins.mutating and ins.args["sql"] == "INSERT INTO t VALUES ($1)"
    assert bad.operation == "SELECT" and bad.error.startswith("42P01")
    assert copy.operation == "COPY" and copy.mutating
    assert len(sink) == 4


def test_messages_split_anywhere_and_big_ones_are_counted():
    got = []
    m = Messages(lambda k, d: got.append((k, d)), keep="Q")
    stream = msg(b"Q", cstr("SELECT 1")) + msg(b"d", b"x" * 100_000) + msg(b"Q", b"y" * 70_000)
    for i in range(0, len(stream), 7):
        m.feed(stream[i:i + 7])
    assert got[0] == ("Q", cstr("SELECT 1")) and got[1] == ("d", b"")
    assert got[2][0] == "Q" and len(got[2][1]) == pg.MAX_KEEP
    m.feed(b"Q\0\0\0\0")  # a length below 4: the stream can't be followed any more
    assert m.dead
    m.feed(msg(b"Q", b"x"))
    assert len(got) == 3


def test_mutating_tags():
    assert mutating_tag("INSERT 0 1") and not mutating_tag("UPDATE 0") and not mutating_tag("")
    assert mutating_tag("CREATE TABLE") and not mutating_tag("SELECT 4") and not mutating_tag("BEGIN")
    assert mutating_tag("COPY 3", "copy t from stdin") and not mutating_tag("COPY 3", "COPY t TO STDOUT")


def test_cancel_requests_and_odd_startups_pass_through(pgproxy):
    proxy, sink, seen, _ = pgproxy
    cancel = (16).to_bytes(4, "big") + (80877102).to_bytes(4, "big") + b"\0\0\0\1\0\0\0\2"
    s = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
    s.sendall(cancel)
    recv_all(s)
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.01)
    assert seen[0] == (80877102, b"\0\0\0\1\0\0\0\2") and not sink
    for bad in ((4).to_bytes(4, "big") + b"\0\0\0\0", (20).to_bytes(4, "big") + (196608).to_bytes(4, "big"), b"\0\0"):
        s = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        s.sendall(bad)
        s.shutdown(socket.SHUT_WR)
        assert recv_all(s) == b""


def test_postgres_upstream_unreachable_and_unix_sockets():
    sink = Sink()
    p = PostgresProxy(("127.0.0.1", dead_port()), sink).start()
    try:
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        s.sendall(startup(user="agent", database="db"))
        assert recv_all(s) == b""
        sink.wait(1)
        assert sink[0].operation == "CONNECT" and sink[0].error.startswith("upstream unreachable")
        assert sink[0].args == {"user": "agent", "database": "db"}
    finally:
        p.stop()
    # a Unix socket upstream (how the adapter reaches a local server)
    seen: list = []
    path = os.path.join(tempfile.mkdtemp(prefix="af", dir="/tmp"), ".s.PGSQL.5432")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()
    tcp = fake_postgres(seen)

    def bridge():
        conn, _ = server.accept()
        up = socket.create_connection(("127.0.0.1", tcp.port))
        from agentfixture.recorder._net import tunnel

        tunnel(Reader(conn), Reader(up))
        close(conn)
        close(up)

    threading.Thread(target=bridge, daemon=True).start()
    sink = Sink()
    p = PostgresProxy(path, sink).start()
    try:
        s, r = connect_pg(p, user="u", database="d")
        s.sendall(msg(b"Q", cstr("SELECT 1")))
        until_ready(r)
        s.close()
        sink.wait(1)
        assert sink[0].operation == "SELECT"
    finally:
        p.stop()
        server.close()
        tcp.close()


def test_postgres_sink_failures_are_contained():
    def angry(call):
        raise RuntimeError("sink bug")

    s = pg.Session(angry)
    s.from_client("Q", cstr("SELECT 1"))
    s.from_server("C", cstr("SELECT 1"))
    s.from_server("Z", b"I")  # logged, the sink fails, nothing breaks
    s.from_server("C", cstr("stray"))  # a reply with nothing waiting for it
    s.from_server("Z", b"I")
    s.from_client("E", cstr(""))
    s.from_client("Q", cstr("SELECT 2"))  # an unsynced extended statement is closed off by the next query
    assert len(s.pending) == 2


# -- SMTP ----------------------------------------------------------------------------------------------------------

def fake_smtp(auth="LOGIN", log=None):
    def handler(sock, r):
        def say(*lines):
            sock.sendall(b"".join(line.encode() + b"\r\n" for line in lines))

        say("220 fake ESMTP")
        while True:
            line = r.read_until(b"\r\n", 100_000)
            if line is None:
                return
            if log is not None:
                log.append(line)
            cmd = line.decode().strip()
            verb = cmd.split(" ", 1)[0].upper()
            if verb in ("EHLO", "HELO"):
                say("250-fake", "250-PIPELINING", "250-8BITMIME", "250-CHUNKING", f"250-AUTH {auth}", "250-STARTTLS",
                    "250 SIZE 1000000")
            elif verb == "MAIL":
                say("552 too big" if "huge" in cmd else "250 sender ok")
            elif verb == "RCPT":
                say("550 no such user" if "nobody" in cmd else "250 recipient ok")
            elif verb == "DATA":
                if "reject-data" in cmd:
                    say("554 no thanks")
                    continue
                say("354 go ahead")
                body = bytearray()
                while not body.endswith(b"\r\n.\r\n") and body != b".\r\n":
                    chunk = r.read_until(b"\r\n", 10_000_000)
                    body += chunk
                say("554 spam" if b"SPAM" in body else "250 queued as ABC")
            elif verb == "BDAT":
                parts = cmd.split()
                if len(parts) < 2:
                    say("501 syntax")
                    continue
                r.read_exact(int(parts[1]))
                say("250 chunk ok")
            elif verb == "AUTH":
                words = cmd.split()
                if words[1].upper() == "PLAIN" and len(words) > 2:
                    say("235 ok")
                    continue
                if len(words) == 2:
                    say("334 VXNlcm5hbWU6")
                    r.read_until(b"\r\n", 1000)
                say("334 UGFzc3dvcmQ6")
                r.read_until(b"\r\n", 1000)
                say("235 2.7.0 Authentication successful")
            elif verb == "STARTTLS":
                say("220 ready")
                while r.read_some():
                    pass
                return
            elif verb == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")

    return Upstream(handler)


@pytest.fixture
def smtpproxy():
    up = fake_smtp()
    sink = Sink()
    p = SMTPProxy(("127.0.0.1", up.port), sink).start()
    yield p, sink
    p.stop()
    up.close()


def test_smtplib_messages_are_logged_with_envelope_and_subject(smtpproxy):
    p, sink = smtpproxy
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "agent@example.test", "ada@example.test", "Refund for order #7 – approved"
    m.set_content(".starts with a dot\n\nand has\n.\nlone dots\n" + "long line " * 2000)
    with smtplib.SMTP("127.0.0.1", p.port, timeout=5) as s:
        s.login("agent", "s3cret-password")
        refused = s.send_message(m, to_addrs=["ada@example.test", "nobody@example.test"])
        assert refused == {"nobody@example.test": (550, b"no such user")}
        s.rset()
        with pytest.raises(smtplib.SMTPDataError):
            s.sendmail("agent@example.test", ["bo@example.test"], b"Subject: buy now\r\n\r\nSPAM\r\n")
        with pytest.raises(smtplib.SMTPSenderRefused):
            s.sendmail("huge@example.test", ["bo@example.test"], b"x")
    sink.wait(3)
    ok, spam, huge = sink
    assert (ok.service, ok.operation, ok.mutating, ok.error) == ("smtp", "send", True, None)
    assert ok.args["sender"] == "agent@example.test" and ok.args["to"] == ["ada@example.test"]
    assert ok.args["rejected"] == ["nobody@example.test"] and ok.args["subject"] == "Refund for order #7 – approved"
    assert ok.args["bytes"] > 20_000 and ok.result["status"] == 250 and ok.result["reply"] == "250 queued as ABC"
    assert spam.error == "SMTP 554 spam" and not spam.mutating and spam.args["subject"] == "buy now"
    assert huge.error == "SMTP 552 too big" and huge.args["sender"] == "huge@example.test"
    assert "s3cret" not in str([(c.args, c.result) for c in sink])


def test_pipelining_bdat_and_rejected_data():
    up = fake_smtp(auth="PLAIN")
    sink = Sink()
    p = SMTPProxy(("127.0.0.1", up.port), sink).start()
    try:
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        r = Reader(s)

        def replies(n):
            out = []
            while len(out) < n:
                line = r.read_until(b"\r\n", 10_000)
                if line[3:4] != b"-":
                    out.append(line)
            return out

        replies(1)
        s.sendall(b"EHLO me\r\nAUTH PLAIN AGFnZW50AHB3\r\n")
        replies(2)
        s.sendall(b"MAIL FROM:<a@x.test> SIZE=10\r\nRCPT TO:<b@x.test>\r\nRCPT TO:<nobody@x.test>\r\nDATA\r\n")
        assert replies(4)[-1].startswith(b"354")
        s.sendall(b"Subject: =?utf-8?q?caf=C3=A9?=\r\n\r\nbody\r\n.\r\n")
        assert replies(1)[0].startswith(b"250")
        s.sendall(b"MAIL FROM:<a@x.test>\r\nRCPT TO:<c@x.test>\r\nBDAT 11\r\nSubject: hiBDAT 6 LAST\r\n\r\nyo\r\n")
        replies(4)
        s.sendall(b"MAIL FROM:<a@x.test>\r\nRCPT TO:<c@x.test>\r\nDATA reject-data\r\n")
        replies(3)
        s.sendall(b"MAIL FROM:<>\r\nRCPT TO:<c@x.test>\r\nDATA\r\n")
        replies(3)
        s.sendall(b".\r\n")  # an empty message: the lone dot right away
        replies(1)
        s.sendall(b"NOOP\r\nRSET\r\nBDAT\r\nQUIT\r\n")
        replies(4)
        s.close()
        sink.wait(4)
        data, bdat, rejected, empty = sink
        assert data.args["to"] == ["b@x.test"] and data.args["rejected"] == ["nobody@x.test"]
        assert data.args["subject"] == "café" and data.args["bytes"] == len(b"Subject: =?utf-8?q?caf=C3=A9?=\r\n\r\nbody\r\n")
        assert bdat.args["subject"] == "hi" and bdat.args["bytes"] == 17 and bdat.mutating
        assert rejected.error == "SMTP 554 no thanks" and "subject" not in rejected.args
        assert empty.args["sender"] == "" and empty.args["bytes"] == 0 and empty.mutating
        assert len(sink) == 4
    finally:
        p.stop()
        up.close()


def test_starttls_stops_the_reading():
    up = fake_smtp()
    sink = Sink()
    p = SMTPProxy(("127.0.0.1", up.port), sink).start()
    try:
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        r = Reader(s)
        r.read_until(b"\r\n", 1000)
        s.sendall(b"STARTTLS\r\n")
        assert r.read_until(b"\r\n", 1000).startswith(b"220")
        s.sendall(b"\x16\x03\x01 pretend this is a TLS handshake\r\nMAIL FROM:<x@y>\r\n")
        s.close()
        sink.wait(1)
        time.sleep(0.1)
        assert [c.operation for c in sink] == ["starttls"] and sink[0].result == {"status": 220}
    finally:
        p.stop()
        up.close()


def test_smtp_upstream_unreachable_and_odd_input():
    sink = Sink()
    p = SMTPProxy(("127.0.0.1", dead_port()), sink).start()
    try:
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        assert recv_all(s).startswith(b"421 ")
        sink.wait(1)
        assert sink[0].operation == "connect" and sink[0].error.startswith("upstream unreachable")
    finally:
        p.stop()
    from agentfixture.recorder.smtp import Session

    def angry(call):
        raise RuntimeError("sink bug")

    sess = Session(angry)
    sess.server(b"220 hi\r\n")
    sess.client(b"x" * 9000)  # an endless line is dropped
    assert not sess.cbuf
    sess.server(b"y" * 9000)
    assert not sess.sbuf
    sess.server(b"250 unexpected\r\n")  # a reply nobody asked for
    sess.client(b"MAIL FROM:<a@b>\r\nDATA\r\n")
    sess.server(b"250 ok\r\n354 go\r\n")
    sess.client(b"Subject: x\r\n\r\nhello")
    sess.client(b" world\r\n.\r\n")
    sess.server(b"250 queued\r\n")  # logged; the sink fails; nothing breaks
    assert sess.mode == "command" and sess.size == 0
    assert _subject(b"Subject: =?bogus?x?abc?=\r\n\r\n") == "=?bogus?x?abc?="
