"""The Google Cloud adapter's Datastore, Bigtable and Spanner services, offline.

Stand-ins answer like the real emulators: the Datastore REST API (Firestore in Datastore mode), the Spanner
REST gateway (a small SQL subset: what the adapter sends, plus simple DML) and, for Bigtable, a small cleartext
HTTP/2 gRPC server built from the adapter's own framing helpers. The real emulators run in
``tests/integration/test_gcp_emulators.py``.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import socket
import socketserver
import stat
import struct
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

from agentfixture import Env
from agentfixture.adapters import _grpc
from agentfixture.adapters import gcp as gcpmod
from agentfixture.adapters._gcp_bigtable import read_rows, set_cell
from agentfixture.adapters._gcp_datastore import from_ds_value, key_path, to_ds_value
from agentfixture.adapters._gcp_spanner import cell, decode, param
from agentfixture.adapters._grpc import Msg, first, message, parse
from agentfixture.adapters.gcp import GCP
from agentfixture.adapters.runtime import ServiceError, free_port
from agentfixture.recorder.h2 import PREFACE, Decoder
from agentfixture.sdk.component import ToolError
from agentfixture.testkit import conformance

HERE = os.path.abspath(__file__)
PAGE = 2  # small pages, so the adapter follows cursors and page tokens


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: dict

    def log_message(self, *a):
        pass

    def send(self, status: int, data=None, raw: bytes | None = None, ctype: str = "application/json"):
        body = raw if raw is not None else json.dumps(data if data is not None else {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        u = urlsplit(self.path)
        self.q = parse_qs(u.query)
        self.p = unquote(u.path)
        with self.state["lock"]:
            self.state["requests"].append((self.command, self.path, self.body))
            if self.p == "/" and self.command == "GET":
                return self.send(200, raw=b"Ok", ctype="text/plain")
            return self.route()

    do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = _handle


# -- Datastore ------------------------------------------------------------------------------------------------------

def _plain(v):
    return from_ds_value(v)


class Datastore(Base):
    """Firestore in Datastore mode's REST API: commit, lookup and runQuery (kinds, kindless, __namespace__,
    keys-only, property filters, limits and cursors)."""

    def gerr(self, code, message, status):
        self.send(code, {"error": {"code": code, "message": message, "status": status}})

    def _norm(self, key):
        ns = (key.get("partitionId") or {}).get("namespaceId", "")
        path = tuple((e["kind"], "id" if "id" in e else "name", str(e.get("id", e.get("name", ""))))
                     for e in key["path"])
        return ns, path

    def _key(self, ns, path):
        out = {"partitionId": {"projectId": self.project, **({"namespaceId": ns} if ns else {})},
               "path": [{"kind": k, t: v} for k, t, v in path]}
        return out

    def route(self):
        st = self.state
        m = re.match(r"^/v1/projects/([^/:]+):(\w+)$", self.p)
        if not m:
            return self.send(404, raw=b"Not Found", ctype="text/plain")
        self.project, verb = m.groups()
        ents = st["entities"]  # (ns, path) -> {"properties", "version"}
        if verb == "commit":
            out = []
            for mut in self.body["mutations"]:
                (op, val), = mut.items()
                if op == "delete":
                    ents.pop(self._norm(val), None)
                    st["version"] += 1
                    out.append({"version": str(st["version"])})
                    continue
                ns, path = self._norm(val["key"])
                res = {}
                if path[-1][2] == "":
                    st["next_id"] += 1
                    path = (*path[:-1], (path[-1][0], "id", str(st["next_id"])))
                    res["key"] = self._key(ns, path)
                if op == "insert" and (ns, path) in ents:
                    return self.gerr(409, "entity already exists", "ALREADY_EXISTS")
                st["version"] += 1
                ents[(ns, path)] = {"properties": val.get("properties") or {}, "version": str(st["version"])}
                out.append({**res, "version": str(st["version"])})
            return self.send(200, {"mutationResults": out})
        if verb == "lookup":
            found, missing = [], []
            for k in self.body["keys"]:
                ns, path = self._norm(k)
                e = ents.get((ns, path))
                (found if e else missing).append({"entity": {"key": self._key(ns, path),
                                                             **({"properties": e["properties"]} if e else {})}})
            return self.send(200, {"found": found, "missing": missing})
        if verb == "runQuery":
            ns = (self.body.get("partitionId") or {}).get("namespaceId", "")
            q = self.body["query"]
            kind = (q.get("kind") or [{}])[0].get("name")
            if kind == "__namespace__":
                names = sorted({n for n, _ in ents})
                rows = [{"entity": {"key": {"partitionId": {"projectId": self.project},
                                            "path": [{"kind": "__namespace__", **({"name": n} if n else {"id": "1"})}]}}}
                        for n in names]
                return self.send(200, {"batch": {"entityResults": rows, "moreResults": "NO_MORE_RESULTS"}})
            hits = [(path, e) for (n, path), e in sorted(ents.items()) if n == ns and (not kind or path[-1][0] == kind)]
            f = (q.get("filter") or {}).get("propertyFilter")
            if f:
                want, op = _plain(f["value"]), f["op"]
                tests = {"EQUAL": lambda a: a == want, "NOT_EQUAL": lambda a: a != want,
                         "LESS_THAN": lambda a: a < want, "GREATER_THAN_OR_EQUAL": lambda a: a >= want,
                         "IN": lambda a: a in want, "NOT_IN": lambda a: a not in want}
                prop = f["property"]["name"]
                hits = [(p, e) for p, e in hits if prop in e["properties"]
                        and tests[op](_plain(e["properties"][prop]))]
            start = int(q.get("startCursor") or 0)
            size = min(PAGE, q.get("limit") or PAGE)
            chunk = hits[start:start + size]
            keys_only = any(p["property"]["name"] == "__key__" for p in q.get("projection") or [])
            rows = [{"entity": {"key": self._key(ns, p), **({} if keys_only else {"properties": e["properties"]})},
                     "version": e["version"]} for p, e in chunk]
            more = "NO_MORE_RESULTS" if start + size >= len(hits) else "NOT_FINISHED"
            batch = {"entityResults": rows, "moreResults": more, "endCursor": str(start + size)} if rows else {
                "moreResults": "NO_MORE_RESULTS"}
            return self.send(200, {"batch": batch})
        return self.send(404, raw=b"Not Found", ctype="text/plain")


# -- Spanner -------------------------------------------------------------------------------------------------------

_CREATE = re.compile(r"CREATE TABLE (\w+) \((.*)\) PRIMARY KEY \(([^)]*)\)(?:,\s*INTERLEAVE IN PARENT (\w+)"
                     r"(?: ON DELETE CASCADE)?)?$", re.S | re.I)


def _split_cols(text):
    out, depth, cur = [], 0, ""
    for ch in text:
        depth += ch in "(<"
        depth -= ch in ")>"
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return [c for c in [*out, cur.strip()] if c]


def _code(t):
    t = t.upper()
    if t.startswith("ARRAY<"):
        return {"code": "ARRAY", "arrayElementType": _code(t[6:-1])}
    return {"code": re.sub(r"\(.*\)", "", t)}


class Spanner(Base):
    """The Spanner emulator's REST gateway: instances, databases, DDL, sessions and a little SQL."""

    def serr(self, http_status, code, message):
        self.send(http_status, {"code": code, "message": message, "details": []})

    def _db(self, path):
        return self.state["dbs"].get(path)

    def route(self):
        st = self.state
        p, cmd = self.p[len("/v1/"):], self.command
        if re.fullmatch(r"projects/[^/]+/instances/[^/]+/(databases/[^/]+/)?operations/[^/]+", p):
            st["polls"] += 1
            return self.send(200, {"name": p, "done": True})
        m = re.fullmatch(r"(projects/[^/]+)/instances", p)
        if m and cmd == "POST":
            st["instances"].add(f"{m.group(1)}/instances/{self.body['instanceId']}")
            assert self.body["instance"]["config"].endswith("/instanceConfigs/emulator-config")
            return self.send(200, {"name": f"{m.group(1)}/instances/{self.body['instanceId']}/operations/op1"})
        if re.fullmatch(r"projects/[^/]+/instances/[^/]+", p) and cmd == "GET":
            return self.send(200, {"name": p}) if p in st["instances"] else self.serr(404, 5, "Instance not found")
        m = re.fullmatch(r"(projects/[^/]+/instances/[^/]+)/databases", p)
        if m and cmd == "GET":
            names = sorted(d for d in st["dbs"] if d.startswith(m.group(1) + "/"))
            i = int(self.q.get("pageToken", ["0"])[0])
            out = {"databases": [{"name": n, "state": "READY"} for n in names[i:i + PAGE]]}
            if i + PAGE < len(names):
                out["nextPageToken"] = str(i + PAGE)
            return self.send(200, out)
        if m and cmd == "POST":
            name = re.search(r"`(.+)`", self.body["createStatement"]).group(1)
            path = f"{m.group(1)}/databases/{name}"
            if path in st["dbs"]:
                return self.serr(409, 6, f"Database already exists: {path}")
            st["dbs"][path] = {"ddl": [], "tables": {}}
            err = self._apply_ddl(st["dbs"][path], self.body.get("extraStatements") or [])
            if err:
                del st["dbs"][path]
                return self.serr(400, 3, err)
            return self.send(200, {"name": f"{path}/operations/create", "done": False})
        m = re.fullmatch(r"(projects/[^/]+/instances/[^/]+/databases/[^/]+)(/ddl|/sessions)?", p)
        if m:
            db = self._db(m.group(1))
            if db is None:
                return self.serr(404, 5, f"Database not found: {m.group(1)}")
            if m.group(2) is None and cmd == "DELETE":
                del st["dbs"][m.group(1)]
                return self.send(200, {})
            if m.group(2) == "/ddl" and cmd == "GET":
                return self.send(200, {"statements": list(db["ddl"])} if db["ddl"] else {})
            if m.group(2) == "/ddl" and cmd == "PATCH":
                err = self._apply_ddl(db, self.body["statements"])
                return self.serr(400, 3, err) if err else self.send(200, {"name": f"{m.group(1)}/operations/ddl"})
            if m.group(2) == "/sessions" and cmd == "POST":
                st["session_n"] += 1
                name = f"{m.group(1)}/sessions/s{st['session_n']}"
                st["sessions"][name] = m.group(1)
                return self.send(200, {"name": name})
        m = re.fullmatch(r"(projects/[^/]+/instances/[^/]+/databases/[^/]+/sessions/[^/:]+):(\w+)", p)
        if m:
            session, verb = m.groups()
            if st.pop("forget_sessions", False) or session not in st["sessions"]:
                st["sessions"].pop(session, None)
                return self.serr(404, 5, f"Session not found: {session}")
            db = self._db(st["sessions"][session])
            if verb == "beginTransaction":
                st["txn"] += 1
                return self.send(200, {"id": base64.b64encode(f"t{st['txn']}".encode()).decode()})
            if verb == "rollback":
                st["rollbacks"] += 1
                return self.send(200, {})
            if verb == "commit":
                if st.get("abort_next"):
                    st["abort_next"] -= 1
                    return self.serr(409, 10, "Transaction was aborted.")
                st["commits"].append(self.body)
                for mut in self.body.get("mutations") or []:
                    err = self._mutate(db, mut)
                    if err:
                        return self.serr(400, 3, err)
                return self.send(200, {"commitTimestamp": "2026-01-01T00:00:00Z"})
            if verb == "executeSql":
                return self._sql(db, self.body)
        return self.serr(404, 5, f"no route {cmd} {p}")

    def _apply_ddl(self, db, statements):
        for s in statements:
            s = " ".join(s.split())
            m = _CREATE.match(s)
            if m:
                name, cols, pk, parent = m.groups()
                columns = {}
                for c in _split_cols(cols):
                    cname, ctype = c.split()[0], c.split()[1]
                    columns[cname] = ctype
                db["tables"][name] = {"columns": columns, "pk": [k.strip() for k in pk.split(",") if k.strip()],
                                      "parent": parent or "", "rows": {}}
            elif re.match(r"DROP TABLE (\w+)$", s, re.I):
                db["tables"].pop(s.split()[-1], None)
            else:
                return f"Error parsing Spanner DDL statement: {s}"
            db["ddl"].append(s)
        return ""

    def _wire(self, v, t):
        return None if v is None else str(v) if t.upper() == "INT64" else v

    def _mutate(self, db, mut):
        (op, val), = mut.items()
        t = db["tables"].get(val["table"])
        if t is None:
            return f"Table not found: {val['table']}"
        if op == "delete":
            assert val["keySet"] == {"all": True}
            t["rows"].clear()
            return ""
        for row in val["values"]:
            rec = dict(zip(val["columns"], row, strict=True))
            if any(t["columns"][c].upper() == "INT64" and v is not None and not isinstance(v, str)
                   for c, v in rec.items()):
                return "Invalid value for INT64: expected a string"
            key = tuple(rec.get(k) for k in t["pk"])
            if op == "insert" and key in t["rows"]:
                return "Row already exists"
            t["rows"][key] = {**t["rows"].get(key, {}), **rec}
        return ""

    def _result(self, fields, rows, count=None):
        rs = {"metadata": {"rowType": {"fields": [{"name": n, "type": _code(t)} for n, t in fields]}},
              "rows": rows}
        if count is not None:
            rs["stats"] = {"rowCountExact": str(count)}
        return self.send(200, rs)

    def _sql(self, db, body):
        sql = " ".join(body["sql"].split())
        params = body.get("params") or {}
        if "table_type" in sql and self.state.get("old_emulator"):
            return self.serr(400, 3, "Column not found: table_type")
        if "information_schema.tables" in sql:
            return self._result([("table_name", "STRING"), ("parent_table_name", "STRING")],
                                [[n, t["parent"] or None] for n, t in db["tables"].items()])
        if "information_schema.columns" in sql:
            rows = [[n, c, ty, "NEVER"] for n, t in sorted(db["tables"].items()) for c, ty in t["columns"].items()]
            return self._result([("table_name", "STRING"), ("column_name", "STRING"), ("spanner_type", "STRING"),
                                 ("is_generated", "STRING")], rows)
        if "information_schema.index_columns" in sql:
            rows = [[n, k] for n, t in sorted(db["tables"].items()) for k in t["pk"]]
            return self._result([("table_name", "STRING"), ("column_name", "STRING")], rows)
        m = re.match(r"SELECT (.+) FROM `?(\w+)`?(?: WHERE (\w+) = @(\w+))?(?: ORDER BY .+)?$", sql)
        if m:
            cols, table, wcol, wparam = m.groups()
            t = db["tables"].get(table)
            if t is None:
                return self.serr(400, 3, f"Table not found: {table}")
            names = list(t["columns"]) if cols == "*" else [c.strip().strip("`") for c in cols.split(",")]
            rows = [r for _, r in sorted(t["rows"].items(), key=lambda kv: [str(x) for x in kv[0]])]
            if wcol:
                rows = [r for r in rows if str(r.get(wcol)) == str(params[wparam])]
            return self._result([(c, t["columns"][c]) for c in names],
                                [[self._wire(r.get(c), t["columns"][c]) for c in names] for r in rows])
        m = re.match(r"INSERT INTO (\w+) \(([^)]*)\) VALUES \(([^)]*)\)$", sql)
        if m:
            assert "id" in (body.get("transaction") or {}), "DML needs a read-write transaction"
            table, cols, vals = m.groups()
            t = db["tables"][table]
            rec = {c.strip(): params[v.strip().lstrip("@")] for c, v in zip(cols.split(","), vals.split(","),
                                                                            strict=True)}
            t["rows"][tuple(rec.get(k) for k in t["pk"])] = rec
            return self._result([], [], count=1)
        m = re.match(r"DELETE FROM (\w+) WHERE TRUE$", sql)
        if m:
            t = db["tables"][m.group(1)]
            n = len(t["rows"])
            t["rows"].clear()
            return self._result([], [], count=n)
        if sql == "SELECT @x AS x":
            return self._result([("x", "STRING")], [[params["x"]]])
        return self.serr(400, 3, f"Syntax error: {sql}")


HANDLERS = {"datastore": Datastore, "spanner": Spanner}


def new_state():
    return {"lock": threading.Lock(), "requests": [], "entities": {}, "version": 0, "next_id": 1000,
            "instances": set(), "dbs": {}, "sessions": {}, "session_n": 0, "txn": 0, "commits": [], "polls": 0,
            "rollbacks": 0}


class _LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind does a reverse DNS lookup (socket.getfqdn) that can stall for longer than the
        # startup timeouts on GitHub's macOS runners. These stand-ins only serve 127.0.0.1, so skip it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def serve(service, port=0, state=None):
    state = state if state is not None else new_state()
    h = type(f"{service}Handler", (HANDLERS[service],), {"state": state})
    srv = _LocalServer(("127.0.0.1", port), h)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return state, srv


# -- Bigtable: a small gRPC server ------------------------------------------------------------------------------------

class GrpcServer:
    """Cleartext HTTP/2 with prior knowledge, one gRPC call per stream, like grpc-go. It opens its receive
    window only as data arrives (so a big request waits for WINDOW_UPDATE), pings the client, pads DATA frames
    and splits header blocks into CONTINUATION frames, so the client's handling of each is exercised."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.calls: list[str] = []
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def close(self):
        self.closed = True
        self.sock.close()

    @staticmethod
    def _recv(c, buf, n):
        while len(buf) < n:
            chunk = c.recv(65536)
            if not chunk:
                raise ConnectionError
            buf += chunk
        out = bytes(buf[:n])
        del buf[:n]
        return out

    def _serve(self, c):
        buf = bytearray()
        dec = Decoder()
        try:
            assert self._recv(c, buf, len(PREFACE)) == PREFACE
            c.sendall(_grpc.frame(_grpc.SETTINGS, 0, 0, struct.pack(">HIHI", 0x4, 65535, 0x5, 16384))
                      + _grpc.frame(_grpc.PING, 0, 0, b"12345678"))
            headers, data = {}, bytearray()
            while True:
                head = self._recv(c, buf, 9)
                length, ftype, flags = int.from_bytes(head[:3], "big"), head[3], head[4]
                sid = int.from_bytes(head[5:9], "big")
                payload = self._recv(c, buf, length)
                if ftype == _grpc.HEADERS:
                    headers = dict(dec.decode(payload))
                elif ftype == _grpc.DATA:
                    data += payload
                    if payload:  # give the window back, as grpc-go does
                        inc = len(payload).to_bytes(4, "big")
                        c.sendall(_grpc.frame(_grpc.WINDOW_UPDATE, 0, 0, inc) + _grpc.frame(_grpc.WINDOW_UPDATE, 0, sid, inc))
                    if flags & _grpc.END_STREAM:
                        self._respond(c, sid, headers, bytes(data))
                        c.settimeout(5)  # like a real server, read on until the client hangs up: closing with
                        while c.recv(65536):  # its acks unread would reset the connection under the response
                            pass
                        return
        except (ConnectionError, OSError):
            pass
        finally:
            c.close()

    def _respond(self, c, sid, headers, body):
        path = headers[":path"]
        self.calls.append(path)
        assert headers["content-type"] == "application/grpc" and headers["te"] == "trailers"
        req = body[5:5 + struct.unpack(">I", body[1:5])[0]]
        try:
            msgs = self.handlers[path](req)
        except _grpc.GrpcError as e:
            block = _grpc.encode_headers([(":status", "200"), ("content-type", "application/grpc"),
                                          ("grpc-status", str(e.code)), ("grpc-message", quote(e.message))])
            c.sendall(_grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, sid, block))
            return
        block = _grpc.encode_headers([(":status", "200"), ("content-type", "application/grpc")])
        half = len(block) // 2  # a header block split across HEADERS and CONTINUATION
        c.sendall(_grpc.frame(_grpc.HEADERS, 0, sid, block[:half]) + _grpc.frame(_grpc.CONTINUATION, _grpc.END_HEADERS,
                                                                               sid, block[half:]))
        for m in msgs:
            payload = _grpc.grpc_message(m)
            c.sendall(_grpc.frame(_grpc.DATA, _grpc.PADDED, sid, b"\x03" + payload + b"\x00\x00\x00"))
        c.sendall(_grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, sid,
                              _grpc.encode_headers([("grpc-status", "0")])))


ADMIN, DATA = "/google.bigtable.admin.v2.BigtableTableAdmin/", "/google.bigtable.v2.Bigtable/"


class Bigtable:
    """The Bigtable emulator's admin and data APIs, as far as the adapter uses them."""

    def __init__(self):
        self.tables: dict[str, dict] = {}  # short name -> {"families": set, "rows": {key: {(f, q): [(ts, v)]}}}
        self.clock = 1_700_000_000_000_000

    def handlers(self):
        return {ADMIN + n: getattr(self, n) for n in ("ListTables", "GetTable", "CreateTable", "DeleteTable",
                                                      "ModifyColumnFamilies", "DropRowRange")} | {
            DATA + n: getattr(self, n) for n in ("MutateRow", "ReadRows")}

    def _table(self, name):
        short = name.decode().rsplit("/", 1)[-1]
        if short not in self.tables:
            raise _grpc.GrpcError(5, f'table "{name.decode()}" not found')
        return self.tables[short]

    def ListTables(self, req):
        f = parse(req)
        names = sorted(self.tables)
        start = int(first(f, 3, b"0") or b"0")
        out = [message((1, f"{first(f, 1).decode()}/tables/{n}")) for n in names[start:start + 1]]
        token = str(start + 1) if start + 1 < len(names) else ""
        return [message((1, out), (2, token))]

    def GetTable(self, req):
        t = self._table(first(parse(req), 1))
        return [message((1, first(parse(req), 1)), (3, [message((1, f), (2, Msg())) for f in sorted(t["families"])]))]

    def CreateTable(self, req):
        f = parse(req)
        name = first(f, 2).decode()
        if name in self.tables:
            raise _grpc.GrpcError(6, f"table {name} already exists")
        fams = {first(parse(e), 1).decode() for e in parse(first(f, 3, b"")).get(3, [])}
        self.tables[name] = {"families": fams, "rows": {}}
        return [message((1, name))]

    def DeleteTable(self, req):
        self._table(first(parse(req), 1))
        del self.tables[first(parse(req), 1).decode().rsplit("/", 1)[-1]]
        return [b""]

    def ModifyColumnFamilies(self, req):
        f = parse(req)
        t = self._table(first(f, 1))
        for m in f.get(2, []):
            t["families"].add(first(parse(m), 1).decode())
        return [b""]

    def DropRowRange(self, req):
        f = parse(req)
        assert first(f, 3) == 1
        self._table(first(f, 1))["rows"].clear()
        return [b""]

    def MutateRow(self, req):
        f = parse(req)
        t = self._table(first(f, 1))
        key = first(f, 2)
        for raw in f.get(3, []):
            m = parse(raw)
            if 4 in m:
                t["rows"].pop(key, None)
                continue
            sc = parse(first(m, 1))
            fam = first(sc, 1).decode()
            if fam not in t["families"]:
                raise _grpc.GrpcError(3, f"unknown family {fam!r}")
            ts = _grpc.signed(first(sc, 3, 0))
            if ts == -1:
                self.clock += 1000
                ts = self.clock
            cells = t["rows"].setdefault(key, {}).setdefault((fam, first(sc, 2, b"")), [])
            cells.insert(0, (ts, first(sc, 4, b"")))
            cells.sort(reverse=True)
        return [b""]

    def ReadRows(self, req):
        f = parse(req)
        t = self._table(first(f, 1))
        keys = sorted(t["rows"])
        rowset = parse(first(f, 2, b""))
        if 1 in rowset:
            keys = [k for k in keys if k in rowset[1]]
        for r in rowset.get(2, []):
            rng = parse(r)
            lo, hi = first(rng, 1, b""), first(rng, 3, b"")
            keys = [k for k in keys if k >= lo and (not hi or k < hi)]
        latest = first(parse(first(f, 3, b"")), 12) == 1
        if first(f, 4):
            keys = keys[:first(f, 4)]
        responses = []
        for key in keys:
            chunks = []
            for (fam, qual), versions in sorted(t["rows"][key].items()):
                for ts, value in versions[:1] if latest else versions:
                    head = [(1, key)] if not chunks else []
                    head += [(2, message((1, fam))), (3, message((1, qual))), (4, ts)]
                    if len(value) > 4:  # split a value across two chunks, as big cells are
                        chunks.append(message(*head, (6, value[:4]), (7, len(value))))
                        chunks.append(message((6, value[4:])))
                    else:
                        chunks.append(message(*head, (6, value)))
            chunks[-1] = Msg(chunks[-1] + message((9, True)))
            responses.append(message((1, chunks)))
        return responses or [message()]


@pytest.fixture
def standins():
    started = {s: serve(s) for s in HANDLERS}
    bt = Bigtable()
    grpc = GrpcServer(bt.handlers())
    endpoints = {s: f"127.0.0.1:{srv.server_address[1]}" for s, (_, srv) in started.items()}
    endpoints["bigtable"] = f"127.0.0.1:{grpc.port}"
    states = {s: st for s, (st, _) in started.items()}
    states["bigtable"] = bt
    states["grpc"] = grpc
    yield states, endpoints
    grpc.close()
    for _, srv in started.values():
        srv.shutdown()
        srv.server_close()


NEW = ["datastore", "bigtable", "spanner"]
SEED = {"datastore": {"Customer": {"c1": {"name": "Ada", "tier": "gold"}, "c2": {"name": "Bo", "tier": "silver"},
                                   "c3": {"name": "Cy", "tier": "gold", "blob": b"\x00"}}},
        "bigtable": {"events": {"column_families": ["meta"],
                                "rows": {"u1#1": {"e:type": "login"}, "u2#1": {"e:type": "logout", "e:ip": "10.0.0.1"}}}},
        "spanner": {"shop": {"ddl": ["CREATE TABLE Customers (Id INT64 NOT NULL, Name STRING(MAX)) PRIMARY KEY (Id)",
                                     "CREATE TABLE Orders (Id INT64 NOT NULL, OrderId INT64 NOT NULL, Total FLOAT64, "
                                     "Tags ARRAY<STRING(MAX)>) PRIMARY KEY (Id, OrderId), INTERLEAVE IN PARENT "
                                     "Customers ON DELETE CASCADE"],
                             "rows": {"Customers": [{"Id": 1, "Name": "Ada"}, {"Id": 2, "Name": "Bo"}],
                                      "Orders": [{"Id": 1, "OrderId": 10, "Total": 9.5, "Tags": ["a"]}]}}}}


def _gcp(endpoints, **kw):
    return GCP(services=kw.pop("services", NEW), endpoints={k: v for k, v in endpoints.items() if k != "bigtable"}
               | {"bigtable": endpoints["bigtable"]}, spanner_grpc_endpoint="127.0.0.1:1", **kw)


# -- value helpers ----------------------------------------------------------------------------------------------------

def test_datastore_values_and_keys():
    data = {"s": "x", "i": 3, "f": 1.5, "b": True, "n": None, "l": [1, "a"], "m": {"k": [2.0]}, "raw": b"\x00\xff",
            "long": "x" * 2000, "other": ("t",)}
    v = to_ds_value(data)["entityValue"]["properties"]
    assert v["i"] == {"integerValue": "3"} and v["raw"]["excludeFromIndexes"] and v["long"]["excludeFromIndexes"]
    assert "excludeFromIndexes" not in v["s"]
    back = from_ds_value({"entityValue": {"properties": v}})
    assert back == {**data, "raw": "AP8=", "other": ["t"]}
    assert to_ds_value(object.__new__(type("X", (), {"__str__": lambda s: "obj"}))) == {"stringValue": "obj"}
    assert from_ds_value({"keyValue": {"path": [{"kind": "A", "name": "x"}, {"kind": "B", "id": "7"}]}}) == "A:x/B:7"
    assert from_ds_value({"geoPointValue": {"latitude": 1}}) == {"latitude": 1}
    assert from_ds_value({"timestampValue": "2026-01-01T00:00:00Z"}) == "2026-01-01T00:00:00Z"
    assert from_ds_value({}) is None and key_path({"path": [{"kind": "K"}]}) == "K:None"


def test_spanner_values():
    assert decode("7", {"code": "INT64"}) == 7 and decode("NaN", {"code": "FLOAT64"}) != decode("1", {"code": "INT64"})
    assert decode(["1", None], {"code": "ARRAY", "arrayElementType": {"code": "INT64"}}) == [1, None]
    struct_t = {"code": "STRUCT", "structType": {"fields": [{"name": "a", "type": {"code": "INT64"}}, {"type": {}}]}}
    assert decode(["1", "x"], struct_t) == {"a": 1, "1": "x"}
    assert decode('{"k": 1}', {"code": "JSON"}) == {"k": 1} and decode("{bad", {"code": "JSON"}) == "{bad"
    assert decode(None, {"code": "INT64"}) is None and decode("2026-01-01", {"code": "DATE"}) == "2026-01-01"
    assert param(None) == (None, {"code": "STRING"}) and param(True) == (True, {"code": "BOOL"})
    assert param(3) == ("3", {"code": "INT64"}) and param(1.5) == (1.5, {"code": "FLOAT64"})
    assert param(b"\x00") == ("AA==", {"code": "BYTES"}) and param({"a": 1}) == ('{"a": 1}', {"code": "JSON"})
    assert param([None, 2]) == ([None, "2"], {"code": "ARRAY", "arrayElementType": {"code": "INT64"}})
    assert param([]) == ([], {"code": "ARRAY", "arrayElementType": {"code": "STRING"}}) and param("s")[0] == "s"
    assert cell(None, "INT64") is None and cell(3, "INT64") == "3" and cell("2", "FLOAT64") == 2.0
    assert cell(1, "BOOL") is True and cell(b"\x00", "BYTES(MAX)") == "AA==" and cell("a", "BYTES(10)") == "YQ=="
    assert cell({"a": 1}, "JSON") == '{"a": 1}' and cell("{}", "JSON") == "{}" and cell(5, "STRING(MAX)") == "5"
    assert cell([1, 2], "ARRAY<INT64>") == ["1", "2"]


def test_protobuf_wire_format():
    m = message((1, "name"), (2, 0), (3, -1), (4, b""), (5, Msg()), (6, [b"a", b"b"]), (7, True), (8, False), (9, None))
    f = parse(m)
    assert first(f, 1) == b"name" and _grpc.signed(first(f, 3)) == -1 and first(f, 5) == b"" and f[6] == [b"a", b"b"]
    assert first(f, 7) == 1 and 2 not in f and 4 not in f and 8 not in f and first(f, 99, "d") == "d"
    assert _grpc.varint(300) == b"\xac\x02" and _grpc.signed(5) == 5
    assert parse(b"\x0d\x01\x02\x03\x04\x11" + b"\x00" * 8) == {1: [b"\x01\x02\x03\x04"], 2: [b"\x00" * 8]}
    with pytest.raises(TypeError):
        message((1, 1.5))
    for bad in (b"\x08", b"\x0a\x05ab", b"\x0b", b"\x08" + b"\xff" * 11):
        with pytest.raises(ValueError):
            parse(bad)
    assert _grpc._hpack_int(10, 5) == b"\x0a" and _grpc._hpack_int(1337, 5) == b"\x1f\x9a\x0a"
    long = "v" * 200
    assert Decoder().decode(_grpc.encode_headers([("x-long", long)])) == [("x-long", long)]


def test_read_rows_joins_chunks():
    def chunk(*fields):
        return message(*fields)

    split = [chunk((1, b"r1"), (2, message((1, "f"))), (3, message((1, b"q"))), (4, 5), (6, b"ab"), (7, 4)),
             chunk((6, b"cd")), chunk((3, message((1, b"z"))), (6, b"0"), (9, True))]
    reset = [chunk((1, b"r2"), (2, message((1, "f"))), (3, message((1, b"q"))), (6, b"lost")), chunk((8, True)),
             chunk((1, b"r2"), (2, message((1, "f"))), (3, message((1, b"q"))), (6, b"kept"))]
    commit_only = [chunk((9, True))]
    rows = read_rows([message((1, split)), message((1, reset)), message((1, commit_only))])
    assert rows == [(b"r1", {("f", b"q"): [(5, b"abcd")], ("f", b"z"): [(0, b"0")]}),
                    (b"r2", {("f", b"q"): [(0, b"kept")]})]
    assert set_cell("f", b"q", b"v") == message((1, message((1, "f"), (2, b"q"), (3, -1), (4, b"v"))))


# -- the gRPC client --------------------------------------------------------------------------------------------------

def test_grpc_client_unary_streaming_flow_control_and_errors():
    big = b"x" * 200_000  # bigger than the server's window and the connection's: the client waits for updates
    handlers = {"/t.S/Echo": lambda req: [req], "/t.S/Many": lambda req: [b"a", b"", b"c"],
                "/t.S/Fail": lambda req: (_ for _ in ()).throw(_grpc.GrpcError(5, "no such thing: 100%"))}
    srv = GrpcServer(handlers)
    try:
        addr = f"127.0.0.1:{srv.port}"
        assert _grpc.call(addr, "/t.S/Echo", b"hello") == [b"hello"]
        assert _grpc.call(addr, "/t.S/Echo", big) == [big]
        assert _grpc.call(addr, "/t.S/Many") == [b"a", b"", b"c"]
        with pytest.raises(_grpc.GrpcError) as err:
            _grpc.call(addr, "/t.S/Fail", metadata=[("x-goog-request-params", "a=b")])
        assert err.value.code == 5 and err.value.status == "NOT_FOUND" and str(err.value) == "NOT_FOUND: no such thing: 100%"
    finally:
        srv.close()
    with pytest.raises(ServiceError, match="didn't answer"):
        _grpc.call(f"127.0.0.1:{free_port()}", "/t.S/Echo")


def _raw_server(script):
    """A server that answers the first request with fixed bytes (after reading the preface and headers)."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)

    def run():
        c, _ = sock.accept()
        c.settimeout(0.2)
        try:
            try:
                while c.recv(65536):  # everything the client sends before it waits for an answer
                    pass
            except TimeoutError:
                pass
            c.sendall(script)
            try:
                while c.recv(65536):
                    pass
            except (TimeoutError, OSError):
                pass
        finally:
            c.close()
            sock.close()

    threading.Thread(target=run, daemon=True).start()
    return f"127.0.0.1:{sock.getsockname()[1]}"


def test_grpc_client_protocol_failures():
    ok = _grpc.encode_headers([(":status", "200"), ("content-type", "application/grpc")])
    trailers = _grpc.encode_headers([("grpc-status", "0")])
    cases = {
        "GOAWAY": _grpc.frame(_grpc.GOAWAY, 0, 0, b"\x00\x00\x00\x00\x00\x00\x00\x02"),
        "reset the stream": _grpc.frame(_grpc.RST_STREAM, 0, 1, b"\x00\x00\x00\x08"),
        "HTTP 404": _grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, 1,
                                _grpc.encode_headers([(":status", "404")])),
        "without a gRPC status": _grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, 1, ok),
        "compressed": _grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS, 1, ok)
        + _grpc.frame(_grpc.DATA, 0, 1, b"\x01\x00\x00\x00\x01x")
        + _grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, 1, trailers),
        "unreadable": _grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, 1, b"\xff"),
        "closed the connection": b"",
    }
    for want, script in cases.items():
        with pytest.raises((_grpc.GrpcError, ServiceError), match=want):
            _grpc.call(_raw_server(script), "/t.S/M", b"x", timeout=5)
    # a priority-flagged HEADERS frame with a stream dependency is still read
    prio = _grpc.frame(_grpc.HEADERS, _grpc.END_HEADERS | _grpc.PRIORITY, 1, b"\x00\x00\x00\x00\x10" + ok)
    script = prio + _grpc.frame(_grpc.DATA, 0, 1, _grpc.grpc_message(b"hi")) + _grpc.frame(
        _grpc.HEADERS, _grpc.END_HEADERS | _grpc.END_STREAM, 1, trailers)
    assert _grpc.call(_raw_server(script), "/t.S/M", timeout=5) == [b"hi"]


# -- the adapter --------------------------------------------------------------------------------------------------------

def test_tools_inventory_environ_and_errors(standins):
    states, endpoints = standins
    env = Env.builder("g").with_(_gcp(endpoints, seed=SEED)).deny_egress().build()
    with env.run() as run:
        comp = run.components["gcp"]
        e = run.environ()
        assert e["DATASTORE_EMULATOR_HOST"] == comp.agent_url("datastore").split("://")[1] != endpoints["datastore"]
        assert e["DATASTORE_PROJECT_ID"] == e["DATASTORE_DATASET"] == "sim-project"
        assert e["DATASTORE_HOST"] == "http://" + e["DATASTORE_EMULATOR_HOST"]
        assert e["BIGTABLE_EMULATOR_HOST"].startswith("127.0.0.1:") and e["BIGTABLE_EMULATOR_HOST"] != endpoints["bigtable"]
        assert e["SPANNER_EMULATOR_HOST"] == comp.agent_url("spanner").split("://")[1]
        assert comp._proxies["spanner"].target == "http://127.0.0.1:1"  # agent code's gRPC goes to the gRPC port
        assert e["CLOUDSDK_API_ENDPOINT_OVERRIDES_SPANNER"] == comp._spanner_rest.url + "/"
        assert e["CLOUDSDK_AUTH_DISABLE_CREDENTIALS"] == "true"
        assert "sim-instance" in str(states["spanner"]["instances"]) and states["spanner"]["polls"] >= 2

        inv = run["gcp"]
        assert inv.entities.where(kind="Customer").count() == 3
        assert inv.entities.where(key="c3").first()["data"] == {"name": "Cy", "tier": "gold", "blob": "AA=="}
        assert [t["name"] for t in inv.bigtable_tables] == ["events"]
        assert inv.bigtable_tables.first()["column_families"] == ["e", "meta"]
        assert inv.bigtable_rows.where(row_key="u2#1").first()["cells"] == {"e:ip": "10.0.0.1", "e:type": "logout"}
        assert inv.spanner_databases.first() == {"database": "shop", "tables": 2}
        assert inv.spanner_tables.where(table="Orders").first()["primary_key"] == ["Id", "OrderId"]
        assert inv.spanner_rows.where(table="Orders").first()["data"] == {"Id": 1, "OrderId": 10, "Total": 9.5,
                                                                          "Tags": ["a"]}

        call = run.call
        # Datastore
        assert call("gcp_datastore_list_kinds") == ["Customer"]
        got = call("gcp_datastore_put", {"kind": "Order", "data": {"total": 5}, "parent": "Customer:c1"})
        assert got["key"] == 1001 and got["path"] == "Customer:c1/Order:1001"
        assert call("gcp_datastore_get", {"kind": "Order", "key": 1001, "parent": "Customer:c1"})["data"] == {"total": 5}
        call("gcp_datastore_put", {"kind": "Customer", "key": "c9", "data": {"name": "Eu"}, "namespace": "eu"})
        assert call("gcp_datastore_list_kinds", {"namespace": "eu"}) == ["Customer"]
        gold = call("gcp_datastore_query", {"kind": "Customer", "field": "tier", "op": "==", "value": "gold"})
        assert [r["key"] for r in gold] == ["c1", "c3"]
        assert len(call("gcp_datastore_query", {"kind": "Customer", "limit": 1})) == 1
        assert len(call("gcp_datastore_query", {"kind": "Customer"})) == 3  # three pages of two
        assert [r["key"] for r in call("gcp_datastore_query", {"kind": "Customer", "field": "tier", "op": "in",
                                                                "value": ["silver"]})] == ["c2"]
        assert call("gcp_datastore_delete", {"kind": "Customer", "key": "c2"}) == {"deleted": "Customer:c2"}
        with pytest.raises(ToolError) as err:
            call("gcp_datastore_get", {"kind": "Customer", "key": "c2"})
        assert err.value.code == "not_found"
        with pytest.raises(ToolError, match="must look like"):
            call("gcp_datastore_get", {"kind": "Order", "key": 1, "parent": "nocolon"})
        with pytest.raises(ToolError, match="name"):
            comp._ds_key("K", True)
        assert run["gcp"].entities.where(namespace="eu").count() == 1

        # Bigtable
        assert call("gcp_bigtable_list_tables") == [{"name": "events", "column_families": ["e", "meta"]}]
        assert call("gcp_bigtable_create_table", {"name": "t2", "column_families": ["a", "a"]}) == {
            "name": "t2", "column_families": ["a"]}
        call("gcp_bigtable_write_row", {"table": "events", "row_key": "u3#1", "cells": {"e:type": "login",
                                                                                       "geo:city": "Paris"}})
        assert "geo" in call("gcp_bigtable_list_tables")[0]["column_families"]
        assert call("gcp_bigtable_read_row", {"table": "events", "row_key": "u3#1"})["cells"] == {
            "e:type": "login", "geo:city": "Paris"}
        assert [r["row_key"] for r in call("gcp_bigtable_read_rows", {"table": "events", "prefix": "u2"})] == ["u2#1"]
        assert len(call("gcp_bigtable_read_rows", {"table": "events", "limit": 2})) == 2
        assert call("gcp_bigtable_delete_row", {"table": "events", "row_key": "u3#1"})["deleted"]["row_key"] == "u3#1"
        with pytest.raises(ToolError) as err:
            call("gcp_bigtable_read_row", {"table": "events", "row_key": "u3#1"})
        assert err.value.code == "not_found"
        with pytest.raises(ToolError) as err:
            call("gcp_bigtable_create_table", {"name": "t2", "column_families": ["a"]})
        assert err.value.code == "already_exists" and "ALREADY_EXISTS" in err.value.message
        with pytest.raises(ToolError, match="family:column"):
            call("gcp_bigtable_write_row", {"table": "events", "row_key": "x", "cells": {"nocolon": "v"}})
        with pytest.raises(ToolError, match="isn't a table id"):
            call("gcp_bigtable_read_rows", {"table": "a/b"})
        assert call("gcp_bigtable_delete_table", {"name": "t2"}) == {"deleted": "t2"}
        with pytest.raises(ToolError) as err:
            call("gcp_bigtable_delete_table", {"name": "t2"})
        assert err.value.code == "not_found"

        # Spanner
        assert call("gcp_spanner_list_databases") == [{"database": "shop", "tables": ["Customers", "Orders"]}]
        tables = call("gcp_spanner_list_tables", {"database": "shop"})
        assert tables[1] == {"name": "Orders", "parent": "Customers", "primary_key": ["Id", "OrderId"],
                             "columns": {"Id": "INT64", "OrderId": "INT64", "Total": "FLOAT64",
                                         "Tags": "ARRAY<STRING(MAX)>"}}
        assert call("gcp_spanner_query", {"database": "shop", "sql": "SELECT * FROM Customers WHERE Id = @id",
                                          "params": {"id": 2}}) == [{"Id": 2, "Name": "Bo"}]
        assert call("gcp_spanner_execute", {"database": "shop", "sql": "INSERT INTO Customers (Id, Name) VALUES "
                                            "(@id, @name)", "params": {"id": 3, "name": "Cy"}}) == {
            "database": "shop", "row_count": 1}
        assert len(call("gcp_spanner_query", {"database": "shop", "sql": "SELECT * FROM Customers"})) == 3
        assert call("gcp_spanner_query", {"database": "shop", "sql": "SELECT @x AS x", "params": {"x": "y"}}) == [
            {"x": "y"}]
        with pytest.raises(ToolError) as err:
            call("gcp_spanner_execute", {"database": "shop", "sql": "UPDATE nothing"})
        assert err.value.code == "invalid_request" and "INVALID_ARGUMENT: Syntax error" in err.value.message
        assert states["spanner"]["rollbacks"] == 1
        created = call("gcp_spanner_create_database", {"name": "audit", "ddl": [
            "CREATE TABLE Log (Id INT64, Msg STRING(MAX)) PRIMARY KEY (Id)"]})
        assert created == {"database": "audit", "tables": ["Log"]}
        ddl = call("gcp_spanner_update_ddl", {"database": "audit", "statements": [
            "CREATE TABLE More (Id INT64) PRIMARY KEY (Id)"]})["ddl"]
        assert len(ddl) == 2
        with pytest.raises(ToolError, match="Error parsing"):
            call("gcp_spanner_update_ddl", {"database": "audit", "statements": ["ALTER nothing"]})
        with pytest.raises(ToolError) as err:
            call("gcp_spanner_create_database", {"name": "audit"})
        assert err.value.code == "already_exists" and err.value.message.endswith("ALREADY_EXISTS: Database already "
                                                                                 "exists: projects/sim-project/"
                                                                                 "instances/sim-instance/databases/audit")
        with pytest.raises(ToolError, match="valid database id"):
            call("gcp_spanner_list_tables", {"database": "Bad Name"})
        states["spanner"]["forget_sessions"] = True  # the emulator lost the session: a new one is opened
        assert call("gcp_spanner_drop_database", {"name": "audit"}) == {"dropped": "audit"}
        assert len(call("gcp_spanner_query", {"database": "shop", "sql": "SELECT * FROM Customers"})) == 3
        states["spanner"]["abort_next"] = 1  # another transaction held the database: retried
        call("gcp_spanner_execute", {"database": "shop", "sql": "DELETE FROM Orders WHERE TRUE"})

        mutating = {a.op for a in run.log if a.component == "gcp" and a.mutating}  # failed calls changed nothing
        assert {"datastore_put", "bigtable_write_row", "spanner_execute", "spanner_update_ddl"} <= mutating
        assert not {"datastore_query", "bigtable_read_rows", "spanner_query", "spanner_list_tables"} & mutating
        assert comp.describe()[0] == "emulators: datastore (endpoint), bigtable (endpoint), spanner (endpoint)"
        assert not run.blocked
    assert run["gcp"].spanner_rows.where(table="Customers").count() == 3  # the last inventory is kept


def test_snapshot_and_restore(standins):
    states, endpoints = standins
    with Env.builder("g").with_(_gcp(endpoints, seed=SEED)).build().run() as run:
        comp = run.components["gcp"]
        start = comp.dump()
        call = run.call
        call("gcp_datastore_put", {"kind": "Customer", "key": "c1", "data": {"name": "Changed"}})
        call("gcp_datastore_delete", {"kind": "Customer", "key": "c2"})
        call("gcp_datastore_put", {"kind": "Extra", "data": {"x": 1}, "namespace": "eu"})
        call("gcp_bigtable_write_row", {"table": "events", "row_key": "u1#1", "cells": {"e:type": "changed"}})
        call("gcp_bigtable_create_table", {"name": "extra", "column_families": ["x"]})
        call("gcp_spanner_execute", {"database": "shop", "sql": "INSERT INTO Customers (Id, Name) VALUES (@id, @n)",
                                     "params": {"id": 9, "n": "New"}})
        call("gcp_spanner_create_database", {"name": "extra"})
        assert comp.dump() != start
        run.reset()
        assert comp.dump() == start
        # the parent table changed, so its interleaved child is rewritten too (deleting parents cascades)
        last = states["spanner"]["commits"][-1]["mutations"]
        assert [next(iter(m)) for m in last] == ["delete", "delete", "insert", "insert"]
        assert last[0]["delete"]["table"] == "Orders" and last[2]["insert"]["table"] == "Customers"
        call("gcp_bigtable_delete_table", {"name": "events"})
        call("gcp_spanner_update_ddl", {"database": "shop", "statements": ["DROP TABLE Orders"]})
        run.reset()
        assert comp.dump() == start
        # nothing changed since: restoring writes nothing
        before = (len(states["spanner"]["commits"]), len(states["grpc"].calls),
                  len([r for r in states["datastore"]["requests"] if r[1].endswith(":commit")]))
        run.reset()
        after = (len(states["spanner"]["commits"]), len(states["grpc"].calls),
                 len([r for r in states["datastore"]["requests"] if r[1].endswith(":commit")]))
        assert after[0] == before[0] and after[2] == before[2]
        assert not [c for c in states["grpc"].calls[before[1]:] if c.endswith(("MutateRow", "CreateTable",
                                                                               "DropRowRange"))]
        # a column family added since the snapshot: the table is created again
        call("gcp_bigtable_write_row", {"table": "events", "row_key": "u1#1", "cells": {"new:c": "v"}})
        run.reset()
        assert comp.dump() == start


def test_old_spanner_emulator_and_seed_validation(standins):
    states, endpoints = standins
    states["spanner"]["old_emulator"] = True  # no information_schema.tables.table_type
    spanner_only = {"spanner": SEED["spanner"]}
    with Env.builder("g").with_(_gcp(endpoints, services=["spanner"], seed=spanner_only)).build().run() as run:
        assert run["gcp"].spanner_tables.count() == 2
        assert run.components["gcp"].examples == [("spanner_list_databases", {})]
    with pytest.raises(ValueError, match="aren't running"):
        Env.builder("g").with_(_gcp(endpoints, services=["datastore"], seed=SEED)).build().run().start()
    bad = {"spanner": {"db2": {"ddl": [], "rows": {"Nope": [{"a": 1}]}}}}
    with pytest.raises(ValueError, match="no table 'Nope'"):
        Env.builder("g").with_(_gcp(endpoints, services=["spanner"], seed=bad)).build().run().start()
    with pytest.raises(ValueError, match="seed keys must be"):
        Env.builder("g").with_(_gcp(endpoints, seed={"bigquery": {}})).build().run().start()


def test_conformance_with_stand_ins(standins):
    _, endpoints = standins
    assert conformance(_gcp(endpoints), examples=[
        ("datastore_put", {"kind": "K", "key": "k", "data": {"a": 1}}),
        ("bigtable_create_table", {"name": "conf", "column_families": ["f"]}),
        ("spanner_create_database", {"name": "conf"}), ("datastore_list_kinds", {})]).ok


def test_spanner_operation_errors(standins):
    states, endpoints = standins
    with Env.builder("g").with_(_gcp(endpoints, services=["spanner"])).build().run() as run:
        comp = run.components["gcp"]
        with pytest.raises(ToolError, match="boom"):
            comp._sp_wait({"name": "x", "done": True, "error": {"message": "boom"}}, "op")
        with pytest.raises(ToolError, match="still running"):
            comp._sp_wait({"name": "projects/p/instances/i/operations/x"}, "op", timeout=0)


# -- starting the emulators ---------------------------------------------------------------------------------------------

def _script(path, body: str):
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def bin_dir(tmp_path, monkeypatch):
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    return d


SERVE = f"""
import sys, time
sys.path.insert(0, {os.path.dirname(HERE)!r})
import test_gcp_more as t
service, port, extra = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
open(__import__("os").environ["ARGS_LOG"], "a").write(" ".join([service, *extra]) + "\\n")
if service == "bigtable":
    srv = t.GrpcServer(t.Bigtable().handlers())
    import socket, threading
    # forward the requested port to the in-process gRPC server
    lsock = socket.socket(); lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lsock.bind(("127.0.0.1", port)); lsock.listen(16)
    def pipe(a, b):
        try:
            while (d := a.recv(65536)):
                b.sendall(d)
        except OSError:
            pass
        finally:
            a.close(); b.close()
    while True:
        c, _ = lsock.accept()
        u = socket.create_connection(("127.0.0.1", srv.port))
        threading.Thread(target=pipe, args=(c, u), daemon=True).start()
        threading.Thread(target=pipe, args=(u, c), daemon=True).start()
else:
    t.serve(service, port)
    while True:
        time.sleep(1)
"""


def test_local_commands_gcloud_and_binaries(bin_dir, tmp_path, monkeypatch):
    log = tmp_path / "args.log"
    monkeypatch.setenv("ARGS_LOG", str(log))
    runner = _script(tmp_path / "serve.py", SERVE)
    _script(bin_dir / "gcloud", f"""
        import re, subprocess, sys
        args = sys.argv[1:]
        port = re.search(r"--host-port=127.0.0.1:(\\d+)", " ".join(args)).group(1)
        service = "datastore" if "datastore-mode" in " ".join(args) else "bigtable"
        sys.exit(subprocess.Popen([{sys.executable!r}, {str(runner)!r}, service, port, *args]).wait())
    """)
    _script(bin_dir / "gateway_main", f"""
        import os, sys
        args = sys.argv[1:]
        os.execv({sys.executable!r}, [{sys.executable!r}, {str(runner)!r}, "spanner", args[args.index("--http_port") + 1],
                 *args])
    """)
    with Env.builder("g").with_(GCP(services=NEW, backend="local", project="my-sim-project",
                                    startup_timeout=15)).build().run() as run:
        comp = run.components["gcp"]
        assert comp.describe()[0] == "emulators: datastore (local), bigtable (local), spanner (local)"
        run.call("gcp_datastore_put", {"kind": "K", "key": "k", "data": {}})
        run.call("gcp_bigtable_create_table", {"name": "t", "column_families": ["f"]})
        assert run.call("gcp_spanner_list_databases") == []
        grpc_port = comp._backends["spanner"].proc.ports["grpc"]
        assert comp._proxies["spanner"].target == f"http://127.0.0.1:{grpc_port}"
    lines = log.read_text().splitlines()
    assert any("emulators firestore start --database-mode=datastore-mode --project=my-sim-project" in x for x in lines)
    assert any("beta emulators bigtable start --host-port=127.0.0.1:" in x for x in lines)
    assert any(f"--hostname 127.0.0.1 --grpc_port {grpc_port} --http_port" in x for x in lines)
    # commands= runs an emulator yourself; Spanner gets {port} (REST) and {grpc}
    cmds = {"spanner": [sys.executable, str(runner), "spanner", "{port}", "grpc={grpc}"],
            "bigtable": [sys.executable, str(runner), "bigtable", "{port}"]}
    gcp = GCP(services=["spanner", "bigtable"], commands=cmds, startup_timeout=20)
    with Env.builder("g").with_(gcp).build().run() as run:
        assert run.call("gcp_spanner_list_databases") == [] and run.call("gcp_bigtable_list_tables") == []
        grpc_port = run.components["gcp"]._backends["spanner"].proc.ports["grpc"]
    assert any(x.endswith(f"grpc={grpc_port}") for x in log.read_text().splitlines())


def test_local_alternatives_and_missing_tools(bin_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(gcpmod.sys, "platform", "linux")
    _script(bin_dir / "gcloud", "import sys; sys.exit(1)\n")
    g = GCP(services=NEW)
    assert g._local_command("spanner")[1:5] == ["emulators", "spanner", "start", "--host-port=127.0.0.1:{grpc}"]
    (bin_dir / "gcloud").unlink()
    _script(bin_dir / "cbtemulator", "import sys; sys.exit(1)\n")
    assert g._local_command("bigtable")[1:] == ["-host", "127.0.0.1", "-port", "{port}"]
    assert g._local_command("datastore") is None and g._local_command("spanner") is None
    (bin_dir / "cbtemulator").unlink()
    for service, need in (("bigtable", "cbtemulator"), ("spanner", "gateway_main"), ("datastore", "gcloud")):
        with pytest.raises(ServiceError, match=need):
            Env.builder("g").with_(GCP(services=[service], backend="local")).build().run().start()
    with pytest.raises(ServiceError, match="needs Docker"):
        Env.builder("g").with_(GCP(services=["spanner"])).build().run().start()


def test_docker_backend_images_ports_and_commands(bin_dir, tmp_path, monkeypatch):
    log, pids = tmp_path / "docker.log", tmp_path / "pids"
    monkeypatch.setenv("ARGS_LOG", str(tmp_path / "args.log"))
    runner = _script(tmp_path / "serve.py", SERVE)
    _script(bin_dir / "docker", f"""
        import os, signal, subprocess, sys
        args = sys.argv[1:]
        open({str(log)!r}, "a").write(" ".join(args) + "\\n")
        if args[0] == "info":
            print("27.0")
        elif args[0] == "run":
            pubs = {{a.split(":")[2]: a.split(":")[1] for a in args if a.count(":") == 2 and a.startswith("127.")}}
            line = " ".join(args)
            service = "spanner" if "spanner" in line else "datastore" if "datastore-mode" in line else "bigtable"
            port = pubs.get("9020") or pubs.get("8081") or pubs.get("8086")
            p = subprocess.Popen([{sys.executable!r}, {str(runner)!r}, service, port], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            open({str(pids)!r}, "a").write(str(p.pid) + "\\n")
            print("cid")
        elif args[0] == "rm":
            for pid in open({str(pids)!r}).read().split():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
    """)
    gcp = GCP(services=NEW, images={"spanner": "example/spanner:1"}, startup_timeout=20)
    with Env.builder("g").with_(gcp).build().run() as run:
        comp = run.components["gcp"]
        assert comp.describe()[0] == "emulators: datastore (docker), bigtable (docker), spanner (docker)"
        run.call("gcp_datastore_put", {"kind": "K", "key": "k", "data": {}})
        assert run.call("gcp_spanner_list_databases") == []
        grpc = comp._backends["spanner"].proc.ports["grpc"]
        assert run.environ()["SPANNER_EMULATOR_HOST"] != f"127.0.0.1:{grpc}"  # through the recording proxy
    text = log.read_text()
    assert (f"{gcpmod.EMULATORS_IMAGE} gcloud emulators firestore start --database-mode=datastore-mode "
            "--project=sim-project --host-port=0.0.0.0:8081") in text
    assert f"{gcpmod.EMULATORS_IMAGE} gcloud beta emulators bigtable start --host-port=0.0.0.0:8086" in text
    assert f"-p 127.0.0.1:{grpc}:9010" in text and "example/spanner:1\n" in text
    assert text.count("rm -f agentfixture-") == 3


def test_recorded_rest_names():
    from agentfixture.recorder import summaries as s

    def req(method, path, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        return s.Request(method, path, [("content-type", "application/json")], raw, len(raw))

    sp = s.spanner(req("POST", "/v1/projects/p/instances/i/databases/d/sessions/abc:executeSql",
                       {"sql": "  INSERT INTO T (a) VALUES (1)"}), None)
    assert (sp.service, sp.operation, sp.mutating) == ("spanner", "sessions.executeSql", True)
    assert sp.params == {"instance": "i", "database": "d", "sql": "  INSERT INTO T (a) VALUES (1)"}
    sel = s.spanner(req("POST", "/v1/projects/p/instances/i/databases/d/sessions/abc:executeSql",
                        {"sql": "SELECT " + "x" * 300}), None)
    assert not sel.mutating and sel.params["sql"].endswith("…") and len(sel.params["sql"]) == 200
    assert s.spanner(req("POST", "/v1/projects/p/instances/i/databases/d/sessions/abc:commit", {}), None).mutating
    ds = s.google_rest("datastore")(req("POST", "/v1/projects/p:runQuery", {}), None)
    assert (ds.operation, ds.mutating) == ("projects.runQuery", False)
    assert s.google_rest("datastore")(req("POST", "/v1/projects/p:commit", {}), None).mutating
    g = s.grpc
    assert not g("bigtable", "/google.bigtable.v2.Bigtable/ReadRows").mutating
    assert g("bigtable", "/google.bigtable.v2.Bigtable/ReadModifyWriteRow").mutating
    assert g("bigtable", "/google.bigtable.v2.Bigtable/MutateRows").mutating
    assert not g("spanner", "/google.spanner.v1.Spanner/ExecuteStreamingSql").mutating
    assert not g("spanner", "/google.spanner.v1.Spanner/BatchCreateSessions").mutating
    assert g("spanner", "/google.spanner.v1.Spanner/Commit").mutating


def test_error_detail_for_grpc_gateway_bodies():
    from agentfixture.adapters import _cloud

    d = _cloud.error_detail
    assert d('{"code": 5, "message": "Database not found: x\\nmore", "details": []}') == "NOT_FOUND: Database not found: x"
    assert d('{"code": "Conflict", "message": "Resource exists"}') == "Conflict: Resource exists"
    assert d('{"code": 99, "message": ""}') == "99"
    assert d('{"message": "only"}') == "only"


def test_bigtable_readiness_and_deepcopy(standins):
    _, endpoints = standins
    comp = _gcp(endpoints)
    assert comp._bt_ready(gcpmod.Backend("bigtable", url="http://" + endpoints["bigtable"]))
    assert not comp._bt_ready(gcpmod.Backend("bigtable", url=f"http://127.0.0.1:{free_port()}"))
    with Env.builder("g").with_(comp).build().run() as run:
        clone = copy.deepcopy(run.components["gcp"])
        assert not clone.running and clone._sp_sessions == {} and clone.environ() == {}
