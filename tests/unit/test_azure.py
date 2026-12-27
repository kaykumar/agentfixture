"""The Azure adapter, offline: Shared Key signing against Microsoft's documented examples, and the adapter
against a small stand-in for Azurite that answers with Azurite's response shapes and checks signatures.

Run as a script, this file is the stand-in emulator: ``python test_azure.py azurite --blobPort N ...``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import stat
import sys
import textwrap
import threading
import time
import uuid
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

ACCOUNT = "devstoreaccount1"
PAGE = 2  # small pages, so the adapter's paging is exercised


# -- the stand-in Azurite ---------------------------------------------------------------------------------------

class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.containers: dict[str, dict] = {}
        self.queues: dict[str, list[dict]] = {}
        self.tables: dict[str, dict] = {}
        self.requests: list[tuple[str, str, str]] = []


def _xml_error(code: str, msg: str) -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Error>\n  <Code>{code}</Code>\n'
            f"  <Message>{msg}\nRequestId:{uuid.uuid4()}\nTime:2026-01-05T09:00:00.000Z</Message>\n</Error>").encode()


def _page(names: list[str], marker: str) -> tuple[list[str], str]:
    names = sorted(names)
    start = names.index(marker) if marker in names else 0
    chunk = names[start:start + PAGE]
    nxt = names[start + PAGE] if len(names) > start + PAGE else ""
    return chunk, nxt


class Handler(BaseHTTPRequestHandler):
    world: World
    service: str
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    def _send(self, status: int, body: bytes = b"", headers: dict | None = None, ctype: str | None = None):
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, status: int, code: str, msg: str):
        if self.service == "table":
            body = json.dumps({"odata.error": {"code": code, "message": {"lang": "en-US", "value": msg}}}).encode()
            return self._send(status, body, ctype="application/json")
        return self._send(status, _xml_error(code, msg), ctype="application/xml")

    def _authorized(self, body: bytes) -> bool:
        from agentfixture.adapters.azure import authorization

        url = f"http://{self.headers['Host']}{self.path}"
        headers = {k: v for k, v in self.headers.items() if k.lower() != "authorization"}
        return self.headers.get("Authorization") == authorization(self.service, self.command, url, headers)

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        parts = [unquote(p) for p in u.path.split("/")[1:]]
        if not parts or parts[0] != ACCOUNT:
            return self._err(400, "InvalidUri", "bad account")
        if not self._authorized(body):
            return self._err(403, "AuthorizationFailure", "Server failed to authenticate the request.")
        with self.world.lock:
            self.world.requests.append((self.service, self.command, self.path))
            rest = parts[1:]
            return getattr(self, f"_{self.service}")(rest, q, body)

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = _handle

    # blob
    def _blob(self, rest, q, body):
        w = self.world
        if not rest or rest == [""]:
            if q.get("comp") == "list":
                names, nxt = _page(list(w.containers), q.get("marker", ""))
                items = "".join(
                    f"<Container><Name>{escape(n)}</Name><Properties><Etag>0x1</Etag>"
                    + (f"<PublicAccess>{w.containers[n]['access']}</PublicAccess>" if w.containers[n]["access"] else "")
                    + "</Properties></Container>" for n in names)
                xml = (f'<?xml version="1.0" encoding="utf-8"?><EnumerationResults ServiceEndpoint="x">'
                       f"<Containers>{items}</Containers><NextMarker>{nxt}</NextMarker></EnumerationResults>")
                return self._send(200, xml.encode(), ctype="application/xml")
            return self._err(400, "InvalidQueryParameterValue", "bad")
        name = rest[0]
        if len(rest) == 1:
            c = w.containers.get(name)
            if q.get("restype") != "container":
                return self._err(400, "InvalidUri", "bad")
            if self.command == "PUT" and q.get("comp") == "acl":
                if c is None:
                    return self._err(404, "ContainerNotFound", "The specified container does not exist.")
                c["access"] = self.headers.get("x-ms-blob-public-access", "")
                return self._send(200)
            if self.command == "PUT":
                if c is not None:
                    return self._err(409, "ContainerAlreadyExists", "The specified container already exists.")
                w.containers[name] = {"access": self.headers.get("x-ms-blob-public-access", ""), "blobs": {}}
                return self._send(201)
            if c is None:
                return self._err(404, "ContainerNotFound", "The specified container does not exist.")
            if self.command == "DELETE":
                del w.containers[name]
                return self._send(202)
            if q.get("comp") == "list":
                prefix = q.get("prefix", "")
                names, nxt = _page([b for b in c["blobs"] if b.startswith(prefix)], q.get("marker", ""))
                items = "".join(
                    f"<Blob><Name>{escape(b)}</Name><Properties><Content-Length>{len(c['blobs'][b]['data'])}"
                    f"</Content-Length><Content-Type>{c['blobs'][b]['type']}</Content-Type>"
                    f"<Etag>{c['blobs'][b]['etag']}</Etag></Properties></Blob>" for b in names)
                xml = (f'<?xml version="1.0" encoding="utf-8"?><EnumerationResults><Blobs>{items}</Blobs>'
                       f"<NextMarker>{nxt}</NextMarker></EnumerationResults>")
                return self._send(200, xml.encode(), ctype="application/xml")
            return self._err(400, "InvalidQueryParameterValue", "bad")
        c = w.containers.get(name)
        blob = "/".join(rest[1:])
        if c is None:
            return self._err(404, "ContainerNotFound", "The specified container does not exist.")
        if self.command == "PUT":
            if self.headers.get("x-ms-blob-type") != "BlockBlob":
                return self._err(400, "MissingRequiredHeader", "x-ms-blob-type")
            etag = f'"0x{uuid.uuid4().hex[:12].upper()}"'
            c["blobs"][blob] = {"data": body, "type": self.headers.get("Content-Type", ""), "etag": etag}
            return self._send(201, headers={"ETag": etag})
        b = c["blobs"].get(blob)
        if b is None:
            return self._err(404, "BlobNotFound", "The specified blob does not exist.")
        if self.command == "DELETE":
            del c["blobs"][blob]
            return self._send(202)
        return self._send(200, b["data"], ctype=b["type"])

    # queue
    def _queue(self, rest, q, body):
        w = self.world
        if not rest or rest == [""]:
            names, nxt = _page(list(w.queues), q.get("marker", ""))
            items = "".join(f"<Queue><Name>{n}</Name></Queue>" for n in names)
            xml = f"<EnumerationResults><Queues>{items}</Queues><NextMarker>{nxt}</NextMarker></EnumerationResults>"
            return self._send(200, xml.encode(), ctype="application/xml")
        name = rest[0]
        if len(rest) == 1:
            if self.command == "PUT":
                if not 3 <= len(name) <= 63:
                    return self._err(400, "OutOfRangeInput", "The specified resource name length is not within "
                                     "the permissible limits.")
                status = 204 if name in w.queues else 201
                w.queues.setdefault(name, [])
                return self._send(status)
            if name not in w.queues:
                return self._err(404, "QueueNotFound", "The specified queue does not exist.")
            if self.command == "DELETE":
                del w.queues[name]
                return self._send(204)
            return self._send(200, headers={"x-ms-approximate-messages-count": str(len(w.queues[name]))})
        msgs = w.queues.get(name)
        if msgs is None:
            return self._err(404, "QueueNotFound", "The specified queue does not exist.")
        if len(rest) == 3 and self.command == "DELETE":
            for m in msgs:
                if m["id"] == rest[2] and m["pop"] == q.get("popreceipt"):
                    msgs.remove(m)
                    return self._send(204)
            return self._err(404, "MessageNotFound", "The specified message does not exist.")
        if self.command == "DELETE":
            msgs.clear()
            return self._send(204)
        if self.command == "POST":
            text = re.search(rb"<MessageText>(.*)</MessageText>", body, re.S).group(1).decode()
            m = {"id": str(uuid.uuid4()), "text": text, "pop": "", "dequeue": 0, "hidden": False}
            msgs.append(m)
            xml = f"<QueueMessagesList><QueueMessage><MessageId>{m['id']}</MessageId></QueueMessage></QueueMessagesList>"
            return self._send(201, xml.encode(), ctype="application/xml")
        n = int(q.get("numofmessages", 1))
        visible = [m for m in msgs if not m["hidden"]][:n]
        if q.get("peekonly") != "true":
            for m in visible:
                m.update(hidden=True, pop=uuid.uuid4().hex, dequeue=m["dequeue"] + 1)
        items = "".join(f"<QueueMessage><MessageId>{m['id']}</MessageId><PopReceipt>{m['pop']}</PopReceipt>"
                        f"<DequeueCount>{m['dequeue']}</DequeueCount><MessageText>{m['text']}</MessageText>"
                        "</QueueMessage>" for m in visible)
        return self._send(200, f"<QueueMessagesList>{items}</QueueMessagesList>".encode(), ctype="application/xml")

    # table
    def _table(self, rest, q, body):
        w = self.world
        seg = rest[0] if rest else ""
        if seg == "Tables":
            if self.command == "POST":
                name = json.loads(body)["TableName"]
                if name in w.tables:
                    return self._err(409, "TableAlreadyExists", "The table specified already exists.")
                w.tables[name] = {}
                return self._send(204)
            names, nxt = _page(list(w.tables), q.get("NextTableName", ""))
            return self._send(200, json.dumps({"value": [{"TableName": n} for n in names]}).encode(),
                              {"x-ms-continuation-NextTableName": nxt} if nxt else {}, "application/json")
        m = re.match(r"^Tables\('(.*)'\)$", seg)
        if m:
            if m.group(1) not in w.tables:
                return self._err(404, "ResourceNotFound", "The specified resource does not exist.")
            del w.tables[m.group(1)]
            return self._send(204)
        m = re.match(r"^(\w+)\((?:PartitionKey='(.*)',RowKey='(.*)')?\)$", seg)
        if not m or m.group(1) not in w.tables:
            return self._err(404, "TableNotFound", "The table specified does not exist.")
        rows = w.tables[m.group(1)]
        if m.group(2) is None:  # query
            items = sorted(rows.values(), key=lambda e: (e["PartitionKey"], e["RowKey"]))
            f = re.match(r"^PartitionKey eq '(.*)'$", q.get("$filter", ""))
            if f:
                items = [e for e in items if e["PartitionKey"] == f.group(1)]
            start = 0
            if "NextPartitionKey" in q:
                start = next(i for i, e in enumerate(items)
                             if (e["PartitionKey"], e["RowKey"]) == (q["NextPartitionKey"], q["NextRowKey"]))
            size = min(PAGE, int(q.get("$top", PAGE)))
            chunk, more = items[start:start + size], items[start + size:start + size + 1]
            h = {"x-ms-continuation-NextPartitionKey": more[0]["PartitionKey"],
                 "x-ms-continuation-NextRowKey": more[0]["RowKey"]} if more else {}
            return self._send(200, json.dumps({"odata.metadata": "x", "value": chunk}).encode(), h, "application/json")
        key = (m.group(2).replace("''", "'"), m.group(3).replace("''", "'"))
        if self.command == "PUT":
            entity = json.loads(body)
            etag = f"W/\"datetime'{uuid.uuid4().hex}'\""
            rows[key] = {**entity, "PartitionKey": key[0], "RowKey": key[1], "odata.etag": etag,
                         "Timestamp": "2026-01-05T09:00:00Z"}
            return self._send(204, headers={"ETag": etag})
        if key not in rows:
            return self._err(404, "ResourceNotFound", "The specified resource does not exist.")
        if self.command == "DELETE":
            del rows[key]
            return self._send(204)
        return self._send(200, json.dumps(rows[key]).encode(), ctype="application/json")


def serve(ports: dict[str, int], world: World | None = None) -> tuple[World, list[ThreadingHTTPServer]]:
    world = world or World()
    servers = []
    for svc, port in ports.items():
        h = type(f"{svc}Handler", (Handler,), {"world": world, "service": svc})
        srv = ThreadingHTTPServer(("127.0.0.1", port), h)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        servers.append(srv)
    return world, servers


def _main(argv: list[str]) -> None:  # pragma: no cover - runs in a subprocess
    flags = [a for a in argv if a.startswith("--")]
    ports = {s: int(argv[argv.index(f"--{s}Port") + 1]) for s in ("blob", "queue", "table") if f"--{s}Port" in argv}
    if not ports:  # the stand-in docker passes blob=PORT ...
        ports = {s: int(p) for s, p in (x.split("=") for x in argv if "=" in x)}
    with open(os.environ.get("STANDIN_ARGS", os.devnull), "a") as f:
        f.write(json.dumps(argv) + "\n")
    if "--fail" in flags:
        sys.stderr.write("azurite: bad option\n")
        sys.exit(2)
    serve(ports)
    while True:
        time.sleep(1)


if __name__ == "__main__":  # pragma: no cover
    import http.server as _hs
    import socketserver as _ss

    def _bind_without_dns(self):  # skip HTTPServer's reverse DNS lookup, slow on macOS CI (see conftest.py)
        _ss.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]

    _hs.HTTPServer.server_bind = _bind_without_dns
    try:
        import agentfixture  # noqa: F401
    except ImportError:
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
    _main([a for a in sys.argv[1:] if a not in ("--yes", "azurite@3")])
    raise SystemExit(0)


# -- tests ------------------------------------------------------------------------------------------------------

import pytest  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.adapters import _cloud  # noqa: E402
from agentfixture.adapters import azure as az  # noqa: E402
from agentfixture.adapters.azure import Azure, checks  # noqa: E402
from agentfixture.adapters.runtime import ServiceError, free_port  # noqa: E402
from agentfixture.sdk.component import ToolError  # noqa: E402
from agentfixture.testkit import conformance  # noqa: E402

HERE = os.path.abspath(__file__)


def test_string_to_sign_matches_microsofts_examples():
    # https://learn.microsoft.com/rest/api/storageservices/authorize-with-shared-key
    h = {"x-ms-date": "Fri, 26 Jun 2015 23:39:12 GMT", "x-ms-version": "2015-02-21"}
    url = "http://myaccount.blob.core.windows.net/mycontainer?restype=container&comp=metadata&timeout=20"
    assert az.string_to_sign("GET", url, h, "myaccount") == (
        "GET\n\n\n\n\n\n\n\n\n\n\n\nx-ms-date:Fri, 26 Jun 2015 23:39:12 GMT\nx-ms-version:2015-02-21\n"
        "/myaccount/mycontainer\ncomp:metadata\nrestype:container\ntimeout:20")
    # Content-Length of zero is an empty line from version 2015-02-21 on
    put = "http://myaccount/mycontainer?restype=container&timeout=30"
    assert az.string_to_sign("PUT", put, {**h, "Content-Length": "0"}, "myaccount") == (
        "PUT\n\n\n\n\n\n\n\n\n\n\n\nx-ms-date:Fri, 26 Jun 2015 23:39:12 GMT\nx-ms-version:2015-02-21\n"
        "/myaccount/mycontainer\nrestype:container\ntimeout:30")
    list_blobs = ("http://myaccount.blob.core.windows.net/mycontainer?restype=container&comp=list"
                  "&include=snapshots&include=metadata&include=uncommittedblobs")
    assert az.canonicalized_resource("myaccount", list_blobs) == (
        "/myaccount/mycontainer\ncomp:list\ninclude:metadata,snapshots,uncommittedblobs\nrestype:container")
    assert az.canonicalized_resource("myaccount", "https://myaccount-secondary.blob.core.windows.net/mycontainer/myblob") \
        == "/myaccount/mycontainer/myblob"
    assert az.canonicalized_resource("a", "http://h") == "/a/"


def test_string_to_sign_header_rules_and_table_format():
    h = {"Content-Type": "text/plain", "Content-Length": "5", "X-MS-Meta-Two": "a  b\t c", "x-ms-date": "D",
         "x-ms-version": "V", "If-Match": "*", "Range": "bytes=0-1"}
    sts = az.string_to_sign("put", "http://127.0.0.1:1/devstoreaccount1/c/b", h)
    assert sts == ("PUT\n\n\n5\n\ntext/plain\n\n\n*\n\n\nbytes=0-1\nx-ms-date:D\nx-ms-meta-two:a b c\nx-ms-version:V\n"
                   "/devstoreaccount1/devstoreaccount1/c/b")  # the emulator's account appears twice, as documented
    t = az.table_string_to_sign("GET", "http://127.0.0.1:1/devstoreaccount1/Tables?comp=list&x=1",
                                {"x-ms-date": "Sun, 11 Oct 2009 19:52:39 GMT", "Content-Type": "application/json"})
    assert t == "GET\n\napplication/json\nSun, 11 Oct 2009 19:52:39 GMT\n/devstoreaccount1/devstoreaccount1/Tables?comp=list"
    assert az.table_string_to_sign("GET", "http://h/a/T()", {"Date": "D"}, "a") == "GET\n\n\nD\n/a/a/T()"
    auth = az.authorization("blob", "GET", "http://h/a", {"x-ms-date": "D"}, "acct", az.DEV_KEY)
    assert re.match(r"^SharedKey acct:[A-Za-z0-9+/]{43}=$", auth)


def test_signing_agrees_with_the_azure_sdk_when_installed():
    """Cross-check with the official SDK's signer (skipped unless azure-storage-blob is installed)."""
    auth_mod = pytest.importorskip("azure.storage.blob._shared.authentication")
    from types import SimpleNamespace

    from azure.core.pipeline.transport import HttpRequest

    url = "http://127.0.0.1:10000/devstoreaccount1/c/x%20y.txt?restype=container&comp=list&prefix=a%2Fb"
    headers = {"x-ms-date": formatdate(usegmt=True), "x-ms-version": "2021-08-06", "Content-Type": "text/plain",
               "Content-Length": "3", "x-ms-blob-type": "BlockBlob"}
    req = SimpleNamespace(http_request=HttpRequest("PUT", url, headers=dict(headers)),
                          context=SimpleNamespace(transport=None))
    auth_mod.SharedKeyCredentialPolicy(ACCOUNT, az.DEV_KEY).on_request(req)
    assert az.authorization("blob", "PUT", url, headers) == req.http_request.headers["Authorization"]


def test_connection_string_and_constructor_validation():
    cs = az.connection_string({"blob": "http://127.0.0.1:1/devstoreaccount1", "table": "http://127.0.0.1:3/x"})
    assert cs == ("DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=" + az.DEV_KEY
                  + ";BlobEndpoint=http://127.0.0.1:1/devstoreaccount1;TableEndpoint=http://127.0.0.1:3/x;")
    with pytest.raises(ValueError, match="services must be"):
        Azure(services=["servicebus"])
    with pytest.raises(ValueError, match="services must be"):
        Azure(services=[])
    with pytest.raises(ValueError, match="backend must be"):
        Azure(backend="cloud")
    with pytest.raises(ValueError, match="unknown services"):
        Azure(endpoints={"files": "x"})
    blob_only = Azure(services=["blob"])
    assert all(t.startswith("blob_") for t in blob_only.tool_names())
    assert blob_only.environ() == {} and blob_only.dump() == {} and blob_only.mode == "emulator"
    assert Azure.checks is checks and "no_public_containers" in dir(checks)
    with pytest.raises(AttributeError, match="No built-in check"):
        _ = checks.nope


@pytest.fixture
def standin():
    ports = {"blob": free_port(), "queue": free_port(), "table": free_port()}
    world, servers = serve(ports)
    endpoints = {s: f"http://127.0.0.1:{p}/{ACCOUNT}" for s, p in ports.items()}
    yield world, endpoints
    for s in servers:
        s.shutdown()
        s.server_close()


SEED = {"containers": {"invoices": {"blobs": {"2026/01.txt": "January", "raw.bin": b"\x00\xff"}},
                       "public-site": {"public_access": "blob"}},
        "queues": {"jobs": ["first", "second & <third>"]},
        "tables": {"customers": [{"PartitionKey": "eu", "RowKey": "1", "name": "Ada"},
                                 {"PartitionKey": "eu", "RowKey": "2", "name": "O'Neil"},
                                 {"PartitionKey": "us", "RowKey": "3", "name": "Bo"}]}}


def test_tools_inventory_and_checks_against_the_stand_in(standin):
    world, endpoints = standin
    env = Env.builder("az").with_(Azure(endpoints=endpoints, seed=SEED)).deny_egress().build()
    with env.run() as run:
        inv = run["azure"]
        assert [c["name"] for c in inv.containers] == ["invoices", "public-site"]
        assert inv.containers.where(name="public-site").first()["public_access"] == "blob"
        assert inv.blobs.count() == 2 and inv.queues.first() == {"name": "jobs", "messages": 2}
        assert inv.tables.first() == {"name": "customers", "entities": 3}
        assert inv.entities.where(name="O'Neil").exists()
        assert "containers" in dir(inv) and "containers=2" in repr(inv)
        with pytest.raises(AttributeError, match="no table"):
            _ = inv.vms
        with pytest.raises(AttributeError):
            _ = inv._private
        public = run.check(checks.no_public_containers(run), "no public containers")
        assert public is None
        assert checks.no_public_containers(run)() is False

        call = run.call
        assert call("azure_blob_set_public_access", {"container": "public-site", "public_access": "none"})
        assert checks.no_public_containers(run, "azure")() is True
        assert call("azure_blob_create_container", {"name": "reports"}) == {"name": "reports", "public_access": "none"}
        assert call("azure_blob_put", {"container": "reports", "name": "q1/sum mary.txt", "content": "ok"})["size"] == 2
        assert call("azure_blob_list", {"container": "reports", "prefix": "q1/"})[0]["name"] == "q1/sum mary.txt"
        assert call("azure_blob_get", {"container": "reports", "name": "q1/sum mary.txt"})["content"] == "ok"
        assert call("azure_blob_get", {"container": "invoices", "name": "raw.bin"})["content_base64"] == "AP8="
        assert call("azure_blob_delete", {"container": "reports", "name": "q1/sum mary.txt"})
        assert [c["name"] for c in call("azure_blob_list_containers")] == ["invoices", "public-site", "reports"]
        assert call("azure_blob_delete_container", {"name": "reports"}) == {"deleted": "reports"}

        assert call("azure_queue_create", {"name": "emails"}) == {"name": "emails"}
        assert call("azure_queue_send", {"queue": "emails", "message": "hi"})["message_id"]
        assert [q["messages"] for q in call("azure_queue_list")] == [1, 2]
        assert call("azure_queue_peek", {"queue": "jobs"})[1]["text"] == "second & <third>"
        got = call("azure_queue_receive", {"queue": "jobs", "max_messages": 5})
        assert [m["text"] for m in got] == ["first", "second & <third>"]
        assert call("azure_queue_receive", {"queue": "jobs"}) == []
        assert call("azure_queue_delete", {"name": "emails"}) == {"deleted": "emails"}

        assert call("azure_table_create", {"name": "orders"}) == {"name": "orders"}
        assert call("azure_table_list") == ["customers", "orders"]
        call("azure_table_upsert", {"table": "orders", "partition_key": "eu", "row_key": "o'1",
                                    "properties": {"total": 9.5, "paid": True}})
        assert call("azure_table_get", {"table": "orders", "partition_key": "eu", "row_key": "o'1"}) == {
            "total": 9.5, "paid": True, "PartitionKey": "eu", "RowKey": "o'1"}
        assert len(call("azure_table_query", {"table": "customers"})) == 3
        assert [e["RowKey"] for e in call("azure_table_query", {"table": "customers", "filter": "PartitionKey eq 'eu'"})] \
            == ["1", "2"]
        assert len(call("azure_table_query", {"table": "customers", "top": 1})) == 1
        call("azure_table_delete_entity", {"table": "orders", "partition_key": "eu", "row_key": "o'1"})
        assert call("azure_table_delete", {"name": "orders"}) == {"deleted": "orders"}

        mutating = {a.op: a.mutating for a in run.log if a.component == "azure"}
        assert mutating["blob_put"] and mutating["queue_receive"] and not mutating["blob_list"]
        assert not mutating["queue_peek"] and not mutating["table_query"]

        with pytest.raises(ToolError) as e:
            call("azure_blob_get", {"container": "invoices", "name": "missing.txt"})
        assert e.value.code == "not_found" and "BlobNotFound" in e.value.message
        with pytest.raises(ToolError) as e:
            call("azure_blob_create_container", {"name": "invoices"})
        assert e.value.code == "already_exists"
        with pytest.raises(ToolError, match="OutOfRangeInput"):
            call("azure_queue_create", {"name": "q"})
        with pytest.raises(ToolError, match="TableAlreadyExists"):
            call("azure_table_create", {"name": "customers"})
        assert run.log[-1].error and not run.blocked
        assert any(line.startswith("emulators: blob (endpoint)") for line in run.components["azure"].describe())
    # after the run stops the last inventory stays readable, and checks still evaluate
    assert run["azure"].containers.count() == 2
    assert run.report().checks[0].status == "pass"
    assert run.components["azure"].describe()[0] == "emulators: stopped"


def test_signatures_are_checked_by_the_stand_in(standin):
    world, endpoints = standin
    env = Env.builder("az").with_(Azure(services=["blob"], endpoints=endpoints)).build()
    with env.run() as run:
        comp = run.components["azure"]
        url = comp.url("blob") + "/?comp=list"
        r = _cloud.http("GET", url, headers={"x-ms-date": formatdate(usegmt=True), "x-ms-version": "2021-08-06",
                                             "Authorization": f"SharedKey {ACCOUNT}:AAAA"})
        assert r.status == 403 and "AuthorizationFailure" in _cloud.error_detail(r.text)
        with pytest.raises(ToolError, match="service_not_running"):
            comp.url("queue")


def test_snapshot_and_restore_put_everything_back(standin):
    world, endpoints = standin
    env = Env.builder("az").with_(Azure(endpoints=endpoints, seed=SEED)).build()
    with env.run() as run:
        comp = run.components["azure"]
        start = comp.dump()
        run.call("azure_blob_put", {"container": "invoices", "name": "2026/01.txt", "content": "changed"})
        run.call("azure_blob_put", {"container": "invoices", "name": "new.txt", "content": "new"})
        run.call("azure_blob_set_public_access", {"container": "invoices", "public_access": "container"})
        run.call("azure_blob_delete_container", {"name": "public-site"})
        run.call("azure_blob_create_container", {"name": "extra"})
        run.call("azure_queue_receive", {"queue": "jobs"})
        run.call("azure_queue_create", {"name": "extra-queue"})
        run.call("azure_table_upsert", {"table": "customers", "partition_key": "eu", "row_key": "1",
                                        "properties": {"name": "Changed"}})
        run.call("azure_table_delete_entity", {"table": "customers", "partition_key": "us", "row_key": "3"})
        run.call("azure_table_upsert", {"table": "customers", "partition_key": "zz", "row_key": "9",
                                        "properties": {}})
        run.call("azure_table_create", {"name": "extratable"})
        assert comp.dump() != start
        run.reset()
        assert comp.dump() == start
        assert run.call("azure_blob_get", {"container": "invoices", "name": "2026/01.txt"})["content"] == "January"
        assert [m["text"] for m in run.call("azure_queue_peek", {"queue": "jobs"})] == ["first", "second & <third>"]
        # restoring again when nothing changed rewrites nothing
        n = len(world.requests)
        run.reset()
        writes = [r for r in world.requests[n:] if r[1] in ("PUT", "POST", "DELETE")]
        assert writes == []
        run.call("azure_table_delete", {"name": "customers"})
        run.call("azure_queue_delete", {"name": "jobs"})
        run.reset()
        assert comp.dump() == start
        snap = comp.snapshot()
        run.call("azure_queue_send", {"queue": "jobs", "message": "third"})
        comp.restore(snap)
        assert comp.dump() == start


def test_conformance_with_the_stand_in(standin):
    _, endpoints = standin
    res = conformance(Azure(endpoints=endpoints), examples=[
        ("blob_create_container", {"name": "c1x"}), ("queue_create", {"name": "q1x"}),
        ("table_create", {"name": "t1x"}), ("blob_list_containers", {})])
    assert res.ok


def test_bad_seed_and_failed_provision_stop_cleanly(standin):
    _, endpoints = standin
    with pytest.raises(ValueError, match="seed keys"):
        Env.builder("az").with_(Azure(endpoints=endpoints, seed={"vms": {}})).build().run().start()
    run = Env.builder("az").with_(Azure(services=["blob"], endpoints=endpoints)).build().run()
    comp = run.components["azure"]
    with pytest.raises(RuntimeError, match="isn't running"):
        comp.snapshot()
    with pytest.raises(RuntimeError, match="isn't running"):
        comp.restore("x")
    with pytest.raises(ServiceError, match="didn't answer"):
        Env.builder("az").with_(Azure(services=["blob"], endpoints={"blob": f"127.0.0.1:{free_port()}"},
                                      startup_timeout=0.3)).build().run().start()


def test_deepcopy_gives_a_fresh_unstarted_copy(standin):
    _, endpoints = standin
    env = Env.builder("az").with_(Azure(services=["queue"], endpoints=endpoints, seed={"queues": {"jobs": []}})).build()
    with env.run() as run:
        live = run.components["azure"]
        clone = copy.deepcopy(live)
        assert clone.environ() == {} and not clone.running and clone.tool_names() == live.tool_names()
        assert live.environ()["AZURE_STORAGE_CONNECTION_STRING"].endswith(f"QueueEndpoint={live.agent_url('queue')};")
        assert live.agent_url("queue") != endpoints["queue"] and live.agent_url("queue").endswith("/devstoreaccount1")
        assert live.view().options["services"] == ["queue"]


# -- starting Azurite: local process, npx, Docker ----------------------------------------------------------------

def _script(path, body: str):
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def bin_dir(tmp_path, monkeypatch):
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    monkeypatch.setenv("STANDIN_ARGS", str(tmp_path / "args.log"))
    return d


def _args(tmp_path) -> list[list[str]]:
    return [json.loads(x) for x in (tmp_path / "args.log").read_text().splitlines()]


def _port_closed(url: str) -> bool:
    try:
        _cloud.http("GET", url, timeout=1)
        return False
    except ServiceError:
        return True


def test_local_azurite_from_path_with_flags_and_cleanup(bin_dir, tmp_path):
    _script(bin_dir / "azurite", f"""
        import os, subprocess, sys
        # like npx: the real server is a child process
        child = subprocess.Popen([{sys.executable!r}, {HERE!r}, *sys.argv[1:]])
        sys.exit(child.wait())
    """)
    env = Env.builder("az").with_(Azure(seed={"containers": {"c-one": {}}})).build()
    with env.run() as run:
        comp = run.components["azure"]
        assert comp.describe()[0] == "emulators: blob (local), queue (local), table (local)"
        assert run["azure"].containers.count() == 1
        blob_url = comp.url("blob")
        tmp = comp._tmp
        assert os.path.isdir(tmp)
    argv = _args(tmp_path)[0]
    for flag in ("--inMemoryPersistence", "--disableTelemetry", "--skipApiVersionCheck", "--loose", "--silent"):
        assert flag in argv
    assert argv[argv.index("--blobHost") + 1] == "127.0.0.1"
    assert _port_closed(blob_url), "the emulator's child process kept running"
    assert not os.path.exists(tmp)


def test_explicit_azurite_command_and_startup_failure(bin_dir, tmp_path):
    env = Env.builder("az").with_(Azure(services=["blob"], azurite=[sys.executable, HERE])).build()
    with env.run() as run:
        assert run.call("azure_blob_list_containers") == []
    bad = Env.builder("az").with_(Azure(services=["blob"], azurite=[sys.executable, HERE, "--fail"],
                                        startup_timeout=5)).build()
    with pytest.raises(ServiceError, match="bad option"):
        bad.run().start()
    missing = Env.builder("az").with_(Azure(azurite="no-such-azurite")).build()
    with pytest.raises(ServiceError, match="Azurite isn't installed"):
        missing.run().start()


def test_npx_fallback_and_nothing_installed(bin_dir, tmp_path):
    with pytest.raises(ServiceError, match="Azurite isn't installed"):
        Env.builder("az").with_(Azure(backend="local")).build().run().start()
    _script(bin_dir / "npx", f"""
        import os, sys
        os.execv({sys.executable!r}, [{sys.executable!r}, {HERE!r}, *sys.argv[1:]])
    """)
    with Env.builder("az").with_(Azure(services=["table"])).build().run() as run:
        assert run.call("azure_table_list") == []
    assert _args(tmp_path)[0][:2] != ["--yes", "azurite@3"]  # npx's own arguments were passed through


def _fake_docker(bin_dir, tmp_path):
    log = tmp_path / "docker.log"
    pids = tmp_path / "pids"
    return _script(bin_dir / "docker", f"""
        import os, signal, subprocess, sys
        args = sys.argv[1:]
        open({str(log)!r}, "a").write(" ".join(args) + "\\n")
        if args[0] == "info":
            print("27.0")
        elif args[0] == "run":
            maps = [args[i + 1].split(":") for i, a in enumerate(args) if a == "-p"]
            names = {{"10000": "blob", "10001": "queue", "10002": "table"}}
            spec = [f"{{names[c]}}={{h}}" for _, h, c in maps]
            p = subprocess.Popen([{sys.executable!r}, {HERE!r}, *spec], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            open({str(pids)!r}, "a").write(str(p.pid) + "\\n")
            print("cid")
        elif args[0] == "rm":
            for pid in open({str(pids)!r}).read().split():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
    """), log


def test_docker_backend_runs_the_azurite_image(bin_dir, tmp_path):
    _, log = _fake_docker(bin_dir, tmp_path)
    env = Env.builder("az").with_(Azure(backend="docker", image="example/azurite:test")).build()
    with env.run() as run:
        assert run.components["azure"].describe()[0].startswith("emulators: blob (docker)")
        run.call("azure_queue_create", {"name": "from-docker"})
        assert run["azure"].queues.first()["name"] == "from-docker"
    text = log.read_text()
    assert "example/azurite:test azurite --blobHost 0.0.0.0" in text and "--inMemoryPersistence" in text
    assert "-p 127.0.0.1:" in text and ":10002" in text and "rm -f agentfixture-" in text


def test_auto_prefers_docker_over_npx_and_reports_missing_docker(bin_dir, tmp_path):
    _fake_docker(bin_dir, tmp_path)
    _script(bin_dir / "npx", "import sys; sys.exit(1)\n")
    with Env.builder("az").with_(Azure(services=["blob"])).build().run() as run:
        assert run.components["azure"].describe()[0] == "emulators: blob (docker)"
    (bin_dir / "docker").unlink()
    with pytest.raises(ServiceError, match="needs Docker"):
        Env.builder("az").with_(Azure(backend="docker")).build().run().start()


def test_stop_survives_a_dead_emulator(standin):
    world, endpoints = standin
    run = Env.builder("az").with_(Azure(services=["blob"], endpoints=endpoints)).build().run().start()
    comp = run.components["azure"]
    comp._backends["blob"].url = f"http://127.0.0.1:{free_port()}/{ACCOUNT}"  # as if the emulator died
    run.stop()
    assert comp.dump() == {} and not comp.running
