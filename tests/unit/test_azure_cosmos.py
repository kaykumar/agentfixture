"""The Azure adapter's Cosmos DB service, offline.

A stand-in answers like the Cosmos DB emulator's REST gateway (API for NoSQL): it checks every request's
master-key signature, pages feeds and queries with ``x-ms-continuation``, keeps ``_etag``s and partition keys,
and can refuse database and container feeds the way the vNext emulator's docs say it may. The real emulator
runs in ``tests/integration/test_azure_cosmos_emulator.py``.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

import pytest

from agentfixture import Env
from agentfixture.adapters import azure as az
from agentfixture.adapters._azure_cosmos import cosmos_authorization, cosmos_resource
from agentfixture.adapters.azure import Azure
from agentfixture.adapters.runtime import ServiceError, free_port
from agentfixture.recorder import summaries
from agentfixture.sdk.component import ToolError
from agentfixture.testkit import conformance

HERE = os.path.abspath(__file__)
PAGE = 2


class Cosmos(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: dict

    def log_message(self, *a):
        pass

    def send(self, status, data=None, headers=None):
        body = json.dumps(data if data is not None else {}).encode() if status != 204 else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def err(self, status, code, message):
        self.send(status, {"code": code, "message": message})

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        self.body = json.loads(raw) if raw else None
        path = unquote(urlsplit(self.path).path).strip("/")
        st = self.state
        with st["lock"]:
            st["requests"].append((self.command, path, {k.lower(): v for k, v in self.headers.items()}))
            date = self.headers.get("x-ms-date", "")
            rtype, link = cosmos_resource(path)
            if self.headers.get("Authorization") != cosmos_authorization(self.command, rtype, link, date):
                return self.err(401, "Unauthorized", "The input authorization token can't serve the request.")
            if self.headers.get("x-ms-version") != "2018-12-31":
                return self.err(400, "BadRequest", "x-ms-version")
            return self.route(path.split("/") if path else [])

    do_GET = do_POST = do_PUT = do_DELETE = _handle

    def _etag(self):
        self.state["etag"] += 1
        return f'"{self.state["etag"]:08x}"'

    def _page(self, key, rows):
        start = int(self.headers.get("x-ms-continuation") or 0)
        chunk = rows[start:start + PAGE]
        more = {"x-ms-continuation": str(start + PAGE)} if start + PAGE < len(rows) else {}
        return self.send(200, {key: chunk, "_count": len(chunk)}, more)

    def _query(self, rows):
        q = " ".join((self.body or {}).get("query", "").split())
        params = {p["name"]: p["value"] for p in (self.body or {}).get("parameters") or []}
        if self.headers.get("Content-Type") != "application/query+json":
            return None
        if re.fullmatch(r"SELECT \* FROM (c|root)", q, re.I):
            return rows
        m = re.fullmatch(r"SELECT \* FROM c WHERE c\.(\w+) = (@\w+)", q)
        if m:
            return [r for r in rows if r.get(m.group(1)) == params[m.group(2)]]
        m = re.fullmatch(r"SELECT VALUE c\.(\w+) FROM c", q)
        if m:
            return [r.get(m.group(1)) for r in rows]
        return "bad"

    def route(self, segs):
        st, cmd = self.state, self.command
        dbs = st["dbs"]
        isquery = self.headers.get("x-ms-documentdb-isquery") == "True"
        if not segs:
            return self.send(200, {"id": "localhost", "writableLocations": [
                {"name": "South Central US", "databaseAccountEndpoint": f"http://{self.headers['Host']}/"}]})
        if segs == ["dbs"]:
            if cmd == "GET" or isquery:
                if st["no_feeds"]:
                    return self.err(501, "NotImplemented", "Read database feed isn't implemented")
                return self._page("Databases", [{"id": d, "_rid": d} for d in sorted(dbs)])
            name = self.body["id"]
            if name in dbs:
                return self.err(409, "Conflict", "Entity with the specified id already exists in the system.")
            dbs[name] = {}
            return self.send(201, {"id": name})
        db = dbs.get(segs[1])
        if db is None:
            return self.err(404, "NotFound", f"Resource Not Found. Database {segs[1]}")
        if len(segs) == 2:
            if cmd == "GET":
                return self.send(200, {"id": segs[1]})
            del dbs[segs[1]]
            return self.send(204)
        if len(segs) == 3:
            if cmd == "GET" or isquery:
                if st["no_feeds"]:
                    return self.err(501, "NotImplemented", "Read collection feed isn't implemented")
                return self._page("DocumentCollections", [self._coll(n, c) for n, c in sorted(db.items())])
            spec = self.body
            if spec["id"] in db:
                return self.err(409, "Conflict", "Entity with the specified id already exists in the system.")
            st["coll_specs"].append(spec)
            db[spec["id"]] = {"pk": spec["partitionKey"]["paths"], "items": {}}
            return self.send(201, self._coll(spec["id"], db[spec["id"]]))
        coll = db.get(segs[3])
        if coll is None:
            return self.err(404, "NotFound", f"Resource Not Found. Collection {segs[3]}")
        if len(segs) == 4:
            if cmd == "GET":
                return self.send(200, self._coll(segs[3], coll))
            del db[segs[3]]
            return self.send(204)
        items = coll["items"]  # (id, pk json) -> doc
        rows = [d for _, d in sorted(items.items())]
        if len(segs) == 5:
            if isquery:
                if st["no_queries"]:
                    return self.err(400, "BadRequest", "Cross partition query isn't supported")
                got = self._query(rows)
                if got == "bad":
                    return self.err(400, "BadRequest", "Syntax error, incorrect syntax near 'NOPE'.")
                return self._page("Documents", got)
            if cmd == "GET":
                return self._page("Documents", rows)
            doc = dict(self.body)
            pk = self.headers.get("x-ms-documentdb-partitionkey")
            want = json.dumps([self._pk(doc, p) for p in coll["pk"]])
            if json.loads(pk) != json.loads(want):
                return self.err(400, "BadRequest", "PartitionKey extracted from document doesn't match the one "
                                "specified in the header.")
            key = (doc["id"], json.dumps(json.loads(pk)))
            if key in items and self.headers.get("x-ms-documentdb-is-upsert") != "True":
                return self.err(409, "Conflict", "Entity with the specified id already exists in the system.")
            doc.update(_rid="r", _self="s", _etag=self._etag(), _attachments="attachments/", _ts=1)
            created = key not in items
            items[key] = doc
            return self.send(201 if created else 200, doc)
        key = (segs[5], json.dumps(json.loads(self.headers.get("x-ms-documentdb-partitionkey") or "null")))
        if key not in items:
            return self.err(404, "NotFound", "Entity with the specified id does not exist in the system.")
        if cmd == "GET":
            return self.send(200, items[key])
        del items[key]
        return self.send(204)

    @staticmethod
    def _pk(doc, path):
        cur = doc
        for part in [p for p in path.split("/") if p]:
            if not isinstance(cur, dict) or part not in cur:
                return {}
            cur = cur[part]
        return cur

    @staticmethod
    def _coll(name, c):
        return {"id": name, "partitionKey": {"paths": c["pk"], "kind": "Hash"}}


def new_state(**flags):
    return {"lock": threading.Lock(), "requests": [], "dbs": {}, "etag": 0, "coll_specs": [], "no_feeds": False,
            "no_queries": False, **flags}


def serve(port=0, state=None):
    state = state if state is not None else new_state()
    srv = ThreadingHTTPServer(("127.0.0.1", port), type("H", (Cosmos,), {"state": state}))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return state, srv


@pytest.fixture
def cosmos():
    state, srv = serve()
    yield state, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


SEED = {"cosmos": {"shop": {"orders": {"partition_key": "/customer",
                                       "items": [{"id": "o1", "customer": "c1", "total": 5},
                                                 {"id": "o2", "customer": "c2", "total": 7},
                                                 {"id": "o3", "customer": "c1", "total": 9}]},
                            "customers": [{"id": "c1", "name": "Ada"}],
                            "events": {"partition_key": "/tenant,/user", "items": [{"id": "e1", "tenant": "t",
                                                                                     "user": "u"}]}}}}


def test_signing_matches_microsofts_example():
    # https://learn.microsoft.com/rest/api/cosmos-db/access-control-on-cosmosdb-resources ("Example Encoding")
    key = "dsZQi3KtZmCv1ljt3VNWNm7sQUF1y5rJfC6kv5JiwvW0EndXdDku/dkKBp8/ufDToSxLzR4y+O/0H/t4bQtVNw=="
    got = cosmos_authorization("GET", "dbs", "dbs/ToDoList", "Thu, 27 Apr 2017 00:51:12 GMT", key)
    assert got.lower() == "type%3dmaster%26ver%3d1.0%26sig%3dc09pevjrgp2uqrkr934kfbtqhbyc7tvr3ohyqlu%2bc%2bc%3d"
    assert cosmos_resource("") == ("", "") and cosmos_resource("dbs") == ("dbs", "")
    assert cosmos_resource("/dbs/d/colls/") == ("colls", "dbs/d") and cosmos_resource("dbs/d/colls/c") == (
        "colls", "dbs/d/colls/c")
    assert az.cosmos_connection_string("http://h:1") == f"AccountEndpoint=http://h:1/;AccountKey={az.COSMOS_KEY};"


def test_tools_inventory_and_environ(cosmos):
    state, url = cosmos
    env = Env.builder("c").with_(Azure(services=["cosmos"], endpoints={"cosmos": url}, seed=SEED)).build()
    with env.run() as run:
        comp = run.components["azure"]
        e = run.environ()
        assert "AZURE_STORAGE_CONNECTION_STRING" not in e  # no storage services running
        assert e["COSMOS_ENDPOINT"] == comp.agent_url("cosmos") + "/" != url + "/"  # the recording proxy
        assert e["COSMOS_KEY"] == az.COSMOS_KEY
        assert e["AZURE_COSMOS_CONNECTION_STRING"] == f"AccountEndpoint={e['COSMOS_ENDPOINT']};AccountKey={az.COSMOS_KEY};"
        assert state["coll_specs"][-1]["partitionKey"] == {"paths": ["/tenant", "/user"], "kind": "MultiHash",
                                                           "version": 2}
        inv = run["azure"]
        assert inv.cosmos_databases.first() == {"name": "shop", "containers": 3}
        assert inv.cosmos_containers.where(name="orders").first() == {"database": "shop", "name": "orders",
                                                                      "partition_key": "/customer", "items": 3}
        assert inv.cosmos_items.where(id="o2").first()["data"] == {"id": "o2", "customer": "c2", "total": 7}

        call = run.call
        assert call("azure_cosmos_list_databases") == ["shop"]
        assert call("azure_cosmos_list_containers", {"database": "shop"}) == [
            {"name": "customers", "partition_key": "/id"}, {"name": "events", "partition_key": "/tenant,/user"},
            {"name": "orders", "partition_key": "/customer"}]
        assert call("azure_cosmos_get_item", {"database": "shop", "container": "orders", "id": "o3"})["total"] == 9
        assert call("azure_cosmos_get_item", {"database": "shop", "container": "orders", "id": "o3",
                                              "partition_key": "c1"})["customer"] == "c1"
        assert call("azure_cosmos_get_item", {"database": "shop", "container": "customers", "id": "c1"}) == {
            "id": "c1", "name": "Ada"}
        assert call("azure_cosmos_get_item", {"database": "shop", "container": "events", "id": "e1",
                                              "partition_key": ["t", "u"]})["user"] == "u"
        written = call("azure_cosmos_upsert_item", {"database": "shop", "container": "orders",
                                                    "item": {"id": "o4", "customer": "c3", "total": 1, "_etag": "x"}})
        assert written == {"id": "o4", "customer": "c3", "total": 1}
        hits = call("azure_cosmos_query", {"database": "shop", "container": "orders",
                                           "query": "SELECT * FROM c WHERE c.customer = @c", "parameters": {"c": "c1"}})
        assert [h["id"] for h in hits] == ["o1", "o3"]
        assert call("azure_cosmos_query", {"database": "shop", "container": "orders",
                                           "query": "SELECT VALUE c.total FROM c"}) == [5, 7, 9, 1]
        assert len(call("azure_cosmos_query", {"database": "shop", "container": "orders", "limit": 3})) == 3
        assert call("azure_cosmos_delete_item", {"database": "shop", "container": "orders", "id": "o4"})["deleted"][
            "id"] == "o4"
        call("azure_cosmos_create_database", {"name": "audit"})
        assert call("azure_cosmos_create_container", {"database": "audit", "name": "log"}) == {
            "database": "audit", "name": "log", "partition_key": "/id"}
        assert call("azure_cosmos_delete_container", {"database": "audit", "name": "log"}) == {"deleted": "audit/log"}
        assert call("azure_cosmos_delete_database", {"name": "audit"}) == {"deleted": "audit"}

        def fails(tool, args, code, text):
            with pytest.raises(ToolError) as err:
                call(tool, args)
            assert err.value.code == code and text in err.value.message, err.value

        fails("azure_cosmos_create_database", {"name": "shop"}, "already_exists", "Conflict: Entity with the")
        fails("azure_cosmos_get_item", {"database": "shop", "container": "orders", "id": "nope"}, "not_found",
              "No item 'nope'")
        fails("azure_cosmos_get_item", {"database": "shop", "container": "orders", "id": "o1", "partition_key": "zz"},
              "not_found", "NotFound: Entity with the specified id does not exist")
        fails("azure_cosmos_list_containers", {"database": "nope"}, "not_found", "Database nope")
        fails("azure_cosmos_query", {"database": "shop", "container": "orders", "query": "NOPE"}, "invalid_request",
              "BadRequest: Syntax error")
        fails("azure_cosmos_upsert_item", {"database": "shop", "container": "orders", "item": {"customer": "c"}},
              "invalid_arguments", 'string "id"')
        fails("azure_cosmos_create_container", {"database": "shop", "name": "x", "partition_key": "customer"},
              "invalid_arguments", "must be a path")
        fails("azure_cosmos_get_item", {"database": "shop", "container": "a/b", "id": "x"}, "invalid_arguments",
              "can't be empty")
        mutating = {a.op for a in run.log if a.component == "azure" and a.mutating}
        assert {"cosmos_upsert_item", "cosmos_delete_item", "cosmos_create_database"} <= mutating
        assert not {"cosmos_query", "cosmos_get_item", "cosmos_list_containers"} & mutating
        assert comp.describe()[0] == "emulators: cosmos (endpoint)"
        assert comp.examples == [("cosmos_list_databases", {})]


def test_snapshot_and_restore(cosmos):
    state, url = cosmos
    with Env.builder("c").with_(Azure(services=["cosmos"], endpoints={"cosmos": url}, seed=SEED)).build().run() as run:
        comp = run.components["azure"]
        start = comp.dump()
        call = run.call
        call("azure_cosmos_upsert_item", {"database": "shop", "container": "orders", "item": {"id": "o1",
                                                                                              "customer": "c1"}})
        call("azure_cosmos_delete_item", {"database": "shop", "container": "orders", "id": "o2"})
        call("azure_cosmos_upsert_item", {"database": "shop", "container": "orders", "item": {"id": "o9",
                                                                                              "customer": "c9"}})
        call("azure_cosmos_delete_container", {"database": "shop", "name": "customers"})
        call("azure_cosmos_create_container", {"database": "shop", "name": "extra"})
        call("azure_cosmos_create_database", {"name": "other"})
        assert comp.dump() != start
        run.reset()
        assert comp.dump() == start
        # a container recreated with another partition key is recreated again
        call("azure_cosmos_delete_container", {"database": "shop", "name": "orders"})
        call("azure_cosmos_create_container", {"database": "shop", "name": "orders", "partition_key": "/id"})
        run.reset()
        assert comp.dump() == start
        call("azure_cosmos_delete_database", {"name": "shop"})
        run.reset()
        assert comp.dump() == start

        def writes():
            return sum(1 for m, _, h in state["requests"]
                       if m in ("PUT", "DELETE") or m == "POST" and h.get("x-ms-documentdb-isquery") != "True")

        before = writes()
        run.reset()  # nothing changed since the last reset: nothing is written
        assert writes() == before and comp.dump() == start


def test_emulator_without_feeds_or_cross_partition_queries(cosmos):
    state, url = cosmos
    state["no_feeds"] = True
    with Env.builder("c").with_(Azure(services=["cosmos"], endpoints={"cosmos": url}, seed=SEED)).build().run() as run:
        # databases and containers this run made are still listed, from what it created
        assert run.call("azure_cosmos_list_databases") == ["shop"]
        assert len(run.call("azure_cosmos_list_containers", {"database": "shop"})) == 3
        state["no_queries"] = True  # items come from the document feed instead
        assert run["azure"].cosmos_items.count() == 5
        with pytest.raises(ToolError, match="Cross partition"):
            run.call("azure_cosmos_query", {"database": "shop", "container": "orders"})
        assert run.call("azure_cosmos_get_item", {"database": "shop", "container": "orders", "id": "o1"})["total"] == 5
        with pytest.raises(ToolError, match="Database nope"):  # a missing database still says so
            run.call("azure_cosmos_list_containers", {"database": "nope"})


def test_seed_validation_and_storage_plus_cosmos(cosmos, tmp_path):
    from test_azure import ACCOUNT, serve as serve_storage

    _, url = cosmos
    with pytest.raises(ValueError, match="aren't running"):
        Env.builder("c").with_(Azure(services=["blob"], endpoints={"blob": url}, seed=SEED)).build().run().start()
    with pytest.raises(ValueError, match="containers, queues, tables or cosmos"):
        Env.builder("c").with_(Azure(services=["cosmos"], endpoints={"cosmos": url}, seed={"x": 1})).build().run().start()
    port = free_port()
    _, servers = serve_storage({"blob": port})
    blob = f"http://127.0.0.1:{port}/{ACCOUNT}"
    both = Azure(services=["blob", "cosmos"], endpoints={"blob": blob, "cosmos": url}, record=False)
    assert {t.split("_")[0] for t in both.tool_names()} == {"blob", "cosmos"}
    try:
        with Env.builder("c").with_(both).build().run() as run:
            e = run.environ()
            assert e["COSMOS_ENDPOINT"] == url + "/" and f"BlobEndpoint={blob};" in e["AZURE_STORAGE_CONNECTION_STRING"]
            assert "QueueEndpoint" not in e["AZURE_STORAGE_CONNECTION_STRING"]
            assert set(dir(run["azure"])) >= {"containers", "cosmos_databases", "cosmos_items"}
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()


def test_conformance(cosmos):
    _, url = cosmos
    assert conformance(Azure(services=["cosmos"], endpoints={"cosmos": url}), examples=[
        ("cosmos_create_database", {"name": "conf"}), ("cosmos_list_databases", {})]).ok


def test_recorded_names():
    def req(method, path, headers=(), body=b""):
        return summaries.Request(method, path, list(headers), body, len(body))

    s = summaries.cosmos
    assert s(req("GET", "/"), None).operation == "GetDatabaseAccount"
    q = s(req("POST", "/dbs/shop/colls/orders/docs", [("x-ms-documentdb-isquery", "True"),
                                                      ("Content-Type", "application/query+json")],
              json.dumps({"query": "SELECT * FROM c"}).encode()), None)
    assert (q.service, q.operation, q.mutating) == ("cosmos", "QueryItems", False)
    assert q.params == {"database": "shop", "container": "orders", "query": "SELECT * FROM c"}
    up = s(req("POST", "/dbs/shop/colls/orders/docs", [("x-ms-documentdb-is-upsert", "True"),
                                                       ("x-ms-documentdb-partitionkey", '["c1"]')], b"{}"), None)
    assert (up.operation, up.mutating, up.params["partition_key"]) == ("UpsertItem", True, '["c1"]')
    assert s(req("POST", "/dbs/shop/colls/orders/docs", body=b"{}"), None).operation == "CreateItem"
    assert s(req("GET", "/dbs/shop/colls/orders/docs/o1"), None).operation == "ReadItem"
    assert s(req("PUT", "/dbs/shop/colls/orders/docs/o1"), None).operation == "ReplaceItem"
    assert s(req("PATCH", "/dbs/shop/colls/orders/docs/o1"), None).operation == "PatchItem"
    d = s(req("DELETE", "/dbs/shop/colls/orders"), None)
    assert (d.operation, d.mutating, d.params) == ("DeleteContainer", True, {"database": "shop", "container": "orders"})
    assert s(req("GET", "/dbs"), None).operation == "ListDatabases"
    assert s(req("POST", "/dbs"), None).operation == "CreateDatabase"
    assert s(req("GET", "/dbs/shop/colls/orders/pkranges"), None).operation == "ListPartitionKeyRanges"
    assert s(req("POST", "/dbs/shop/colls/orders/sprocs/p"), None).operation == "ExecuteStoredProcedure"


# -- starting the emulator in Docker ------------------------------------------------------------------------------------

def _script(path, body):
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


SERVE = f"""
import sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, {os.path.dirname(HERE)!r})
import test_azure_cosmos as t
port, health = int(sys.argv[1]), int(sys.argv[2])
t.serve(port)
class Ready(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/ready" else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()
    def log_message(self, *a):
        pass
ThreadingHTTPServer(("127.0.0.1", health), Ready).serve_forever()
"""


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    log, pids = tmp_path / "docker.log", tmp_path / "pids"
    runner = _script(tmp_path / "serve.py", SERVE)
    _script(bin_dir / "docker", f"""
        import os, signal, subprocess, sys
        args = sys.argv[1:]
        open({str(log)!r}, "a").write(" ".join(args) + "\\n")
        if args[0] == "info":
            print("27.0")
        elif args[0] == "run":
            env = dict(a.split("=", 1) for a in args if "=" in a and a.split("=")[0].isupper())
            pubs = {{a.split(":")[2]: a.split(":")[1] for a in args if a.count(":") == 2 and a.startswith("127.")}}
            p = subprocess.Popen([{sys.executable!r}, {str(runner)!r}, pubs[env["PORT"]], pubs["8080"]],
                                 start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            open({str(pids)!r}, "a").write(str(p.pid) + "\\n")
            print("cid")
        elif args[0] == "rm":
            for pid in open({str(pids)!r}).read().split():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
    """)
    return log


def test_docker_backend(fake_docker):
    with Env.builder("c").with_(Azure(services=["cosmos"], seed=SEED, startup_timeout=20)).build().run() as run:
        comp = run.components["azure"]
        assert comp.describe()[0] == "emulators: cosmos (docker)"
        assert run.call("azure_cosmos_list_databases") == ["shop"]
        proxy = comp._proxies["cosmos"].port
        # the emulator listens on the proxy's port inside the container, so the endpoint it advertises is the proxy
        assert run.environ()["COSMOS_ENDPOINT"] == f"http://127.0.0.1:{proxy}/"
    line = next(x for x in fake_docker.read_text().splitlines() if x.startswith("run"))
    assert f"PORT={proxy}" in line and "PROTOCOL=http" in line and "GATEWAY_PUBLIC_ENDPOINT=127.0.0.1" in line
    assert f":{proxy} " in line + " " and ":8080" in line and line.endswith(az.COSMOS_IMAGE)
    # recording off: the same port on both sides
    with Env.builder("c").with_(Azure(services=["cosmos"], record=False, cosmos_image="example/cosmos:1",
                                      startup_timeout=20)).build().run() as run:
        port = run.components["azure"]._backends["cosmos"].proc.ports["port"]
        assert run.environ()["COSMOS_ENDPOINT"] == f"http://127.0.0.1:{port}/"
    assert f"-p 127.0.0.1:{port}:{port}" in fake_docker.read_text()


def test_cosmos_needs_docker(monkeypatch):
    with pytest.raises(ServiceError, match="Docker only"):
        Env.builder("c").with_(Azure(services=["cosmos"], backend="local")).build().run().start()
    monkeypatch.setattr(az, "docker_available", lambda: False)
    with pytest.raises(ServiceError, match="needs Docker"):
        Env.builder("c").with_(Azure(services=["cosmos"])).build().run().start()


def test_readiness(cosmos):
    _, url = cosmos
    with Env.builder("c").with_(Azure(services=["cosmos"], endpoints={"cosmos": url})).build().run() as run:
        comp = run.components["azure"]
        b = comp._backends["cosmos"]
        assert comp._cosmos_ready(b)
        b.proc = type("P", (), {"ports": {"health": 1}})()  # a health port that doesn't answer: GET / decides
        assert comp._cosmos_ready(b)
        b.url = "http://127.0.0.1:1"
        assert not comp._cosmos_ready(b)
        b.proc = None
