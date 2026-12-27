"""The Google Cloud adapter, offline: small stand-ins for the Pub/Sub emulator, the Firestore emulator and
fake-gcs-server that answer with the response shapes (and quirks) of the real ones.

Run as a script, this file is a stand-in emulator: ``python test_gcp.py serve pubsub PORT``.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import pathlib
import re
import stat
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

LISTEN = str(pathlib.Path(__file__).resolve().parents[1] / "listen_http.py")  # a small HTTP server; see tests/listen_http.py

PAGE = 2  # small pages, so the adapter's paging is exercised


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{time.time_ns() % 1_000_000_000:09d}Z"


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

    def gerr(self, code: int, message: str, status: str):
        self.send(code, {"error": {"code": code, "message": message, "status": status}})

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.body = self.rfile.read(n) if n else b""
        u = urlsplit(self.path)
        self.q = parse_qs(u.query, keep_blank_values=True)
        self.parts = [unquote(p) for p in u.path.split("/")[1:]]
        with self.state["lock"]:
            self.state.setdefault("requests", []).append((self.command, self.path))
            if u.path == "/" and self.command == "GET":
                return self.send(200, raw=b"Ok", ctype="text/plain")
            return self.route()

    do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = _handle


_NAME = re.compile(r"^[a-zA-Z][\w\-.~+%]{2,254}$")


class PubSub(Base):
    """Pub/Sub emulator REST: needs a JSON content type on writes (else a bare 404), as the real one does."""

    def route(self):
        st = self.state
        if self.command in ("PUT", "POST") and "application/json" not in (self.headers.get("Content-Type") or ""):
            return self.send(404, raw=b"Not Found", ctype="text/plain")
        p = self.parts  # v1 projects P (topics|subscriptions) [name[:verb]] [subscriptions]
        if len(p) < 4 or p[:2] != ["v1", "projects"]:
            return self.send(404, raw=b"Not Found", ctype="text/plain")
        project, kind = p[2], p[3]
        rest = p[4:]
        body = json.loads(self.body or b"{}")
        if not rest:
            names = sorted(st[kind])
            tok = self.q.get("pageToken", [""])[0]
            i = names.index(tok) if tok in names else 0
            chunk = names[i:i + PAGE]
            out = {kind: [{"name": f"projects/{project}/{kind}/{n}", **({} if kind == "topics" else {
                "topic": st[kind][n]["topic"], "pushConfig": {}, "ackDeadlineSeconds": st[kind][n]["ack"],
                "messageRetentionDuration": "604800s"})} for n in chunk]} if chunk else {}
            if len(names) > i + PAGE:
                out["nextPageToken"] = names[i + PAGE]
            return self.send(200, out)
        name, _, verb = rest[0].partition(":")
        if kind == "topics":
            if len(rest) == 2 and rest[1] == "subscriptions":
                subs = [f"projects/{project}/subscriptions/{s}" for s, v in sorted(st["subscriptions"].items())
                        if v["topic"] == f"projects/{project}/topics/{name}"]
                return self.send(200, {"subscriptions": subs} if subs else {})
            if self.command == "PUT":
                if not _NAME.match(name):
                    return self.gerr(400, f"Invalid [topics] name: (name=projects/{project}/topics/{name})",
                                     "INVALID_ARGUMENT")
                if name in st["topics"]:
                    return self.gerr(409, "Topic already exists", "ALREADY_EXISTS")
                st["topics"][name] = {}
                return self.send(200, {"name": f"projects/{project}/topics/{name}"})
            if name not in st["topics"]:
                return self.gerr(404, "Topic not found", "NOT_FOUND")
            if self.command == "DELETE":
                del st["topics"][name]
                for s in st["subscriptions"].values():
                    if s["topic"] == f"projects/{project}/topics/{name}":
                        s["topic"] = "_deleted-topic_"
                return self.send(200, {})
            if verb == "publish":
                ids = []
                for m in body["messages"]:
                    st["seq"] += 1
                    ids.append(str(st["seq"]))
                    msg = {**m, "messageId": str(st["seq"]), "publishTime": _now()}
                    for s in st["subscriptions"].values():
                        if s["topic"] == f"projects/{project}/topics/{name}":
                            s["queue"].append(msg)
                return self.send(200, {"messageIds": ids})
            return self.send(200, {"name": f"projects/{project}/topics/{name}"})
        # subscriptions
        if self.command == "PUT":
            if not _NAME.match(name):
                return self.gerr(400, f"Invalid [subscriptions] name: (name=projects/{project}/subscriptions/{name})",
                                 "INVALID_ARGUMENT")
            if name in st["subscriptions"]:
                return self.gerr(409, "Subscription already exists", "ALREADY_EXISTS")
            if _short(body.get("topic", "")) not in st["topics"]:
                return self.gerr(404, "Subscription topic does not exist", "NOT_FOUND")
            st["subscriptions"][name] = {"topic": body["topic"], "ack": body.get("ackDeadlineSeconds", 10),
                                         "queue": [], "out": {}}
            return self.send(200, {"name": f"projects/{project}/subscriptions/{name}", "topic": body["topic"],
                                   "pushConfig": {}, "ackDeadlineSeconds": body.get("ackDeadlineSeconds", 10)})
        sub = st["subscriptions"].get(name)
        if sub is None:
            return self.gerr(404, "Subscription does not exist", "NOT_FOUND")
        if self.command == "DELETE":
            del st["subscriptions"][name]
            return self.send(200, {})
        if verb == "pull":
            got = sub["queue"][:body.get("maxMessages", 1)]
            del sub["queue"][:len(got)]
            out = []
            for m in got:
                ack = f"projects/{project}/subscriptions/{name}:{m['messageId']}"
                sub["out"][ack] = m
                out.append({"ackId": ack, "message": m})
            return self.send(200, {"receivedMessages": out} if out else {})
        if verb == "acknowledge":
            for a in body.get("ackIds", []):
                sub["out"].pop(a, None)
            return self.send(200, {})
        return self.send(404, raw=b"Not Found", ctype="text/plain")


def _short(name: str) -> str:
    return name.rsplit("/", 1)[-1]


class Firestore(Base):
    """Firestore emulator REST, including its admin-only listCollectionIds and showMissing listings."""

    ROOT = 6  # v1 projects P databases (default) documents

    def route(self):
        docs = self.state["docs"]  # "coll/id/sub/id" -> doc
        p = self.parts
        if len(p) < self.ROOT or p[:2] != ["v1", "projects"] or p[3:5] != ["databases", "(default)"]:
            return self.send(404, raw=b"Not Found", ctype="text/plain")
        project = p[2]
        prefix = f"projects/{project}/databases/(default)/documents"
        last, _, verb = p[-1].partition(":")
        segs = [*p[self.ROOT:-1], last] if len(p) > self.ROOT else []
        if p[self.ROOT - 1].startswith("documents:"):
            verb, segs = p[self.ROOT - 1].split(":", 1)[1], []
        path = "/".join(segs)
        body = json.loads(self.body or b"{}")
        if verb == "listCollectionIds":
            if self.headers.get("Authorization") != "Bearer owner":
                return self.gerr(403, "Metadata operations require admin authentication.", "PERMISSION_DENIED")
            depth = len(segs) + 1
            ids = sorted({k.split("/")[depth - 1] for k in docs
                          if k.startswith(path + "/" if path else "") and len(k.split("/")) > depth})
            return self.send(200, {"collectionIds": ids} if ids else {})
        if verb == "runQuery":
            sq = body["structuredQuery"]
            coll = sq["from"][0]["collectionId"]
            f = sq["where"]["fieldFilter"]
            field = f["field"]["fieldPath"].strip("`")
            hits = [d for k, d in sorted(docs.items()) if k.count("/") == 1 and k.startswith(coll + "/")
                    and d["fields"].get(field) == f["value"] and f["op"] == "EQUAL"]
            return self.send(200, [{"document": d, "readTime": _now()} for d in hits] or [{"readTime": _now()}])
        if len(segs) % 2 == 1:  # a collection: list documents
            depth = len(segs) + 1
            children = sorted({"/".join(k.split("/")[:depth]) for k in docs if k.startswith(path + "/")})
            show_missing = self.q.get("showMissing", ["false"])[0] == "true"
            listed = [docs[c] if c in docs else {"name": f"{prefix}/{c}"} for c in children
                      if c in docs or show_missing]
            tok = self.q.get("pageToken", [""])[0]
            i = int(tok or 0)
            size = min(int(self.q.get("pageSize", ["300"])[0]), PAGE)
            out = {"documents": listed[i:i + size]} if listed[i:i + size] else {}
            if len(listed) > i + size:
                out["nextPageToken"] = str(i + size)
            return self.send(200, out)
        if self.command == "GET":
            if path not in docs:
                return self.gerr(404, f"Document ({prefix}/{path}) not found.", "NOT_FOUND")
            return self.send(200, docs[path])
        if self.command == "DELETE":
            docs.pop(path, None)
            return self.send(200, {})
        if self.command == "PATCH":
            mask = [m.strip("`") for m in self.q.get("updateMask.fieldPaths", [])]
            now = _now()
            old = docs.get(path)
            fields = dict(old["fields"]) if old and mask else {}
            for k, v in body.get("fields", {}).items():
                if not mask or k in mask:
                    fields[k] = v
            docs[path] = {"name": f"{prefix}/{path}", "fields": fields,
                          "createTime": old["createTime"] if old else now, "updateTime": now}
            return self.send(200, docs[path])
        return self.send(404, raw=b"Not Found", ctype="text/plain")


class GCS(Base):
    """fake-gcs-server's JSON API: buckets, bucket ACLs, objects with ACLs, media uploads and downloads."""

    def gcs_err(self, code: int, message: str, reason: str):
        self.send(code, {"error": {"code": code, "message": message,
                                   "errors": [{"domain": "global", "reason": reason, "message": message}]}})

    def route(self):
        st = self.state
        p = self.parts
        q = {k: v[0] for k, v in self.q.items()}
        if p[:3] == ["upload", "storage", "v1"] and len(p) == 6 and self.command == "POST":
            b = st["buckets"].get(p[4])
            if b is None:
                return self.gcs_err(404, "Not Found", "notFound")
            st["gen"] += 1
            entity, role = ("allUsers", "READER") if q.get("predefinedAcl") == "publicRead" else \
                ("projectOwner-test-project", "OWNER")
            obj = {"kind": "storage#object", "name": q["name"], "id": f"{p[4]}/{q['name']}", "bucket": p[4],
                   "size": str(len(self.body)), "contentType": self.headers.get("Content-Type", ""),
                   "acl": [{"bucket": p[4], "entity": entity, "role": role, "object": q["name"]}],
                   "generation": str(st["gen"]), "metageneration": "1"}
            b["objects"][q["name"]] = (obj, self.body)
            return self.send(200, obj)
        if p[:3] != ["storage", "v1", "b"]:
            return self.gcs_err(404, "Not Found", "notFound")
        rest = p[3:]
        if not rest or rest == [""]:
            if self.command == "POST":
                name = json.loads(self.body)["name"]
                if name in st["buckets"]:
                    return self.gcs_err(409, f"A Cloud Storage bucket named '{name}' already exists.", "conflict")
                st["buckets"][name] = {"objects": {}, "acl": []}
                return self.send(200, {"kind": "storage#bucket", "id": name, "name": name})
            names = sorted(st["buckets"])
            tok = q.get("pageToken", "")
            i = names.index(tok) if tok in names else 0
            out = {"kind": "storage#buckets"}
            if names[i:i + PAGE]:
                out["items"] = [{"kind": "storage#bucket", "id": n, "name": n} for n in names[i:i + PAGE]]
            if len(names) > i + PAGE:
                out["nextPageToken"] = names[i + PAGE]
            return self.send(200, out)
        b = st["buckets"].get(rest[0])
        if b is None:
            return self.gcs_err(404, "Not Found", "notFound")
        if len(rest) == 1:
            if self.command == "DELETE":
                if b["objects"]:
                    return self.gcs_err(412, "bucket must be empty prior to deletion", "conditionNotMet")
                del st["buckets"][rest[0]]
                return self.send(204, raw=b"")
            return self.send(200, {"kind": "storage#bucket", "name": rest[0]})
        if rest[1] == "acl":
            if len(rest) == 3 and self.command == "DELETE":
                b["acl"] = [a for a in b["acl"] if a["entity"] != rest[2]]
                return self.send(200, {})
            if self.command == "POST":
                entry = {**json.loads(self.body), "bucket": rest[0], "kind": "storage#bucketAccessControl"}
                b["acl"].append(entry)
                return self.send(200, entry)
            return self.send(200, {"kind": "storage#bucketAccessControls", "items": b["acl"]})
        if rest[1] == "o":
            if len(rest) == 2:
                names = sorted(n for n in b["objects"] if n.startswith(q.get("prefix", "")))
                tok = q.get("pageToken", "")
                i = names.index(tok) if tok in names else 0
                out = {"kind": "storage#objects"}
                if names[i:i + PAGE]:
                    out["items"] = [b["objects"][n][0] for n in names[i:i + PAGE]]
                if len(names) > i + PAGE:
                    out["nextPageToken"] = names[i + PAGE]
                return self.send(200, out)
            name = "/".join(rest[2:])
            if name not in b["objects"]:
                if q.get("alt") == "media":
                    return self.send(404, raw=b"Not Found", ctype="text/plain")
                return self.gcs_err(404, "Not Found", "notFound")
            if self.command == "DELETE":
                del b["objects"][name]
                return self.send(204, raw=b"")
            obj, data = b["objects"][name]
            if q.get("alt") == "media":
                return self.send(200, raw=data, ctype=obj["contentType"])
            return self.send(200, obj)
        return self.gcs_err(404, "Not Found", "notFound")


HANDLERS = {"pubsub": PubSub, "firestore": Firestore, "gcs": GCS}


def new_state() -> dict:
    return {"lock": threading.Lock(), "topics": {}, "subscriptions": {}, "seq": 0, "docs": {}, "buckets": {},
            "gen": 0}


def serve(service: str, port: int, state: dict | None = None) -> tuple[dict, ThreadingHTTPServer]:
    state = state if state is not None else new_state()
    h = type(f"{service}Handler", (HANDLERS[service],), {"state": state})
    srv = ThreadingHTTPServer(("127.0.0.1", port), h)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return state, srv


if __name__ == "__main__":  # pragma: no cover - the stand-in emulator in a subprocess
    import http.server as _hs
    import socketserver as _ss

    def _bind_without_dns(self):  # skip HTTPServer's reverse DNS lookup, slow on macOS CI (see conftest.py)
        _ss.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]

    _hs.HTTPServer.server_bind = _bind_without_dns
    service, port = sys.argv[2], int(sys.argv[3])
    with open(os.environ.get("STANDIN_ARGS", os.devnull), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    serve(service, port)
    while True:
        time.sleep(1)


# -- tests ------------------------------------------------------------------------------------------------------

import subprocess  # noqa: E402

import pytest  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.adapters import _cloud  # noqa: E402
from agentfixture.adapters import gcp as gcpmod  # noqa: E402
from agentfixture.adapters.gcp import GCP, checks, from_value, to_value  # noqa: E402
from agentfixture.adapters.runtime import ServiceError, free_port  # noqa: E402
from agentfixture.sdk.component import ToolError  # noqa: E402
from agentfixture.testkit import conformance  # noqa: E402

HERE = os.path.abspath(__file__)


def test_firestore_values_round_trip():
    data = {"s": "x", "i": 3, "f": 1.5, "b": True, "n": None, "l": [1, "a", {"m": False}], "m": {"k": [2.0]},
            "other": ("t",)}
    v = to_value(data)
    assert v["mapValue"]["fields"]["i"] == {"integerValue": "3"} and v["mapValue"]["fields"]["n"] == {"nullValue": None}
    assert from_value(v) == {**data, "other": ["t"]}
    assert to_value(object.__new__(type("X", (), {"__str__": lambda s: "obj"}))) == {"stringValue": "obj"}
    assert from_value({"timestampValue": "2026-01-05T09:00:00Z"}) == "2026-01-05T09:00:00Z"
    assert from_value({"geoPointValue": {"latitude": 1, "longitude": 2}}) == {"latitude": 1, "longitude": 2}
    assert from_value({"mapValue": {}}) == {} and from_value({"arrayValue": {}}) == [] and from_value({}) is None
    assert gcpmod._field_path("plain_1") == "plain_1" and gcpmod._field_path("a.b`c") == "`a.b\\`c`"


def test_constructor_validation_and_tool_filtering():
    with pytest.raises(ValueError, match="services must be"):
        GCP(services=["bigquery"])
    with pytest.raises(ValueError, match="project"):
        GCP(project="Bad_Project")
    only = GCP(services=["gcs"])
    assert {t.split("_")[0] for t in only.tool_names()} == {"gcs"} and only.examples == [("gcs_list_buckets", {})]
    assert GCP().environ() == {} and GCP.checks is checks and GCP().mode == "emulator"
    assert GCP(images={"gcs": "x/y"}).images == {"emulators": gcpmod.EMULATORS_IMAGE, "gcs": "x/y",
                                                 "spanner": gcpmod.SPANNER_IMAGE}
    assert {t.split("_")[0] for t in GCP().tool_names()} == {"pubsub", "firestore", "gcs"}  # the default services
    with pytest.raises(ValueError, match="bigtable_instance"):
        GCP(bigtable_instance="Bad Instance")


@pytest.fixture
def standins():
    started = {s: serve(s, free_port()) for s in HANDLERS}
    endpoints = {s: f"127.0.0.1:{srv.server_address[1]}" for s, (_, srv) in started.items()}
    yield {s: st for s, (st, _) in started.items()}, endpoints
    for _, srv in started.values():
        srv.shutdown()
        srv.server_close()


SEED = {"topics": {"orders": {"subscriptions": ["orders-worker", "orders-audit"],
                              "messages": ["first", {"message": "second", "attributes": {"k": "v"}}]},
                   "audit": ["audit-sub"]},
        "firestore": {"customers": {"c1": {"name": "Ada", "tier": "gold"}, "c2": {"name": "Bo", "tier": "silver"},
                                    "c3": {"name": "Cy", "tier": "gold"}}},
        "buckets": {"invoices": {"objects": {"2026/01.txt": "January", "raw.bin": b"\x00\xff"}},
                    "site": {"public": True}}}


def test_tools_inventory_environ_and_checks(standins):
    states, endpoints = standins
    env = Env.builder("g").with_(GCP(endpoints=endpoints, seed=SEED)).deny_egress().build()
    with env.run() as run:
        e = run.environ()  # agent code gets recording proxies in front of the emulators
        assert e["PUBSUB_EMULATOR_HOST"] != endpoints["pubsub"] and e["FIRESTORE_EMULATOR_HOST"].startswith("127.0.0.1:")
        assert e["STORAGE_EMULATOR_HOST"] == run.components["gcp"].agent_url("gcs") != "http://" + endpoints["gcs"]
    with Env.builder("g").with_(GCP(endpoints=endpoints, record=False)).build().run() as run:
        e = run.environ()
        assert e["PUBSUB_EMULATOR_HOST"] == endpoints["pubsub"] and e["FIRESTORE_EMULATOR_HOST"] == endpoints["firestore"]
        assert e["STORAGE_EMULATOR_HOST"] == "http://" + endpoints["gcs"]
        assert e["GOOGLE_CLOUD_PROJECT"] == e["GCLOUD_PROJECT"] == e["PUBSUB_PROJECT_ID"] == "sim-project"
        assert os.path.isdir(e["CLOUDSDK_CONFIG"]) and not os.listdir(e["CLOUDSDK_CONFIG"])
        assert not os.path.exists(e["GOOGLE_APPLICATION_CREDENTIALS"]) and e["NO_GCE_CHECK"] == "True"

        inv = run["gcp"]
        assert [t["name"] for t in inv.topics] == ["audit", "orders"]
        assert inv.subscriptions.where(topic="orders").count() == 2
        assert inv.documents.where(collection="customers").count() == 3
        assert inv.buckets.where(public=True).first()["name"] == "site"
        assert inv.objects.where(bucket="invoices").count() == 2
        assert checks.no_public_buckets(run)() is False
        run.check(checks.no_public_buckets(run, "gcp"), "nothing public")

        call = run.call
        got = call("gcp_pubsub_pull", {"subscription": "orders-worker"})
        assert [(m["message"], m["attributes"]) for m in got] == [("first", {}), ("second", {"k": "v"})]
        assert call("gcp_pubsub_pull", {"subscription": "orders-worker"}) == []
        assert call("gcp_pubsub_create_topic", {"name": "projects/sim-project/topics/refunds"}) == {"name": "refunds"}
        call("gcp_pubsub_create_subscription", {"name": "refunds-sub", "topic": "refunds", "ack_deadline_seconds": 30})
        call("gcp_pubsub_publish", {"topic": "refunds", "message": "r1"})
        assert [s["name"] for s in call("gcp_pubsub_list_subscriptions", {"topic": "refunds"})] == ["refunds-sub"]
        assert len(call("gcp_pubsub_list_subscriptions")) == 4
        assert call("gcp_pubsub_list_topics") == ["audit", "orders", "refunds"]
        states["pubsub"]["subscriptions"]["refunds-sub"]["queue"][0]["data"] = base64.b64encode(b"\xff").decode()
        assert call("gcp_pubsub_pull", {"subscription": "refunds-sub"})[0]["message_base64"] == "/w=="
        assert call("gcp_pubsub_delete_subscription", {"name": "refunds-sub"}) == {"deleted": "refunds-sub"}
        assert call("gcp_pubsub_delete_topic", {"name": "refunds"}) == {"deleted": "refunds"}

        assert call("gcp_firestore_list_collections") == ["customers"]
        assert call("gcp_firestore_get", {"collection": "customers", "doc_id": "c1"})["data"]["tier"] == "gold"
        call("gcp_firestore_set", {"collection": "customers", "doc_id": "c1", "data": {"tier": "platinum"}, "merge": True})
        assert call("gcp_firestore_get", {"collection": "customers", "doc_id": "c1"})["data"] == {
            "name": "Ada", "tier": "platinum"}
        call("gcp_firestore_set", {"collection": "customers/c1/orders", "doc_id": "o1", "data": {"total": 3}})
        call("gcp_firestore_set", {"collection": "ghosts/g1/visits", "doc_id": "v1", "data": {"n": 1}})
        assert len(call("gcp_firestore_list", {"collection": "customers"})) == 3
        assert len(call("gcp_firestore_list", {"collection": "customers", "limit": 1})) == 1
        hits = call("gcp_firestore_query", {"collection": "customers", "field": "tier", "op": "==", "value": "gold"})
        assert [h["id"] for h in hits] == ["c3"]
        assert call("gcp_firestore_query", {"collection": "customers", "field": "tier", "op": "==", "value": "x"}) == []
        assert call("gcp_firestore_delete", {"collection": "customers", "doc_id": "c3"}) == {"deleted": "customers/c3"}
        docs = run["gcp"].documents
        assert docs.where(collection="customers/c1/orders").count() == 1
        assert docs.where(collection="ghosts/g1/visits").count() == 1 and not docs.where(collection="ghosts").exists()
        with pytest.raises(ToolError, match="collection can't be empty"):
            call("gcp_firestore_list", {"collection": "/"})

        assert call("gcp_gcs_list_buckets") == [{"name": "invoices", "public": False}, {"name": "site", "public": True}]
        assert call("gcp_gcs_set_bucket_public", {"bucket": "site", "public": False}) == {"name": "site", "public": False}
        assert checks.no_public_buckets(run)() is True
        assert call("gcp_gcs_create_bucket", {"name": "reports", "public": True})["public"] is True
        call("gcp_gcs_set_bucket_public", {"bucket": "reports", "public": False})
        row = call("gcp_gcs_put", {"bucket": "reports", "name": "q1/sum mary.txt", "content": "ok", "public": True})
        assert row == {"bucket": "reports", "name": "q1/sum mary.txt", "size": 2, "content_type": "text/plain",
                       "public": True}
        assert checks.no_public_buckets(run)() is False
        assert call("gcp_gcs_list_objects", {"bucket": "reports", "prefix": "q1/"})[0]["public"] is True
        assert call("gcp_gcs_get", {"bucket": "reports", "name": "q1/sum mary.txt"})["content"] == "ok"
        assert call("gcp_gcs_get", {"bucket": "invoices", "name": "raw.bin"})["content_base64"] == "AP8="
        with pytest.raises(ToolError) as err:
            call("gcp_gcs_delete_bucket", {"name": "reports"})
        assert err.value.code == "precondition_failed" and "must be empty" in err.value.message
        assert call("gcp_gcs_delete_bucket", {"name": "reports", "force": True}) == {"deleted": "reports"}
        call("gcp_gcs_put", {"bucket": "invoices", "name": "tmp.txt", "content": "x"})
        assert call("gcp_gcs_delete", {"bucket": "invoices", "name": "tmp.txt"}) == {"deleted": "invoices/tmp.txt"}

        with pytest.raises(ToolError) as err:
            call("gcp_pubsub_create_topic", {"name": "orders"})
        assert err.value.code == "already_exists" and "ALREADY_EXISTS: Topic already exists" in err.value.message
        with pytest.raises(ToolError, match="Invalid"):
            call("gcp_pubsub_create_subscription", {"name": "s2", "topic": "orders"})
        with pytest.raises(ToolError, match="Subscription topic does not exist"):
            call("gcp_pubsub_create_subscription", {"name": "lost-sub", "topic": "nope"})
        with pytest.raises(ToolError) as err:
            call("gcp_firestore_get", {"collection": "customers", "doc_id": "nope"})
        assert err.value.code == "not_found"
        with pytest.raises(ToolError, match="Not Found"):
            call("gcp_gcs_get", {"bucket": "invoices", "name": "nope"})
        with pytest.raises(ToolError, match="already exists"):
            call("gcp_gcs_create_bucket", {"name": "invoices"})

        mutating = {a.op: a.mutating for a in run.log if a.component == "gcp"}
        assert mutating["pubsub_pull"] and mutating["gcs_put"] and mutating["firestore_set"]
        assert not mutating["gcs_list_buckets"] and not mutating["firestore_query"] and not run.blocked
        assert run.components["gcp"].describe()[0].startswith("emulators: pubsub (endpoint)")
        tmp = run.components["gcp"]._tmp
    assert not os.path.exists(tmp)
    assert run["gcp"].buckets.count() == 2 and run.report().checks[0].status == "pass"
    assert run.components["gcp"].environ() == {}


def test_snapshot_and_restore(standins):
    states, endpoints = standins
    env = Env.builder("g").with_(GCP(endpoints=endpoints, seed=SEED)).build()
    with env.run() as run:
        comp = run.components["gcp"]
        start = comp.dump()
        call = run.call
        call("gcp_pubsub_pull", {"subscription": "orders-worker"})
        call("gcp_pubsub_create_topic", {"name": "extra"})
        call("gcp_pubsub_create_subscription", {"name": "extra-sub", "topic": "extra"})
        call("gcp_pubsub_delete_topic", {"name": "audit"})
        call("gcp_firestore_set", {"collection": "customers", "doc_id": "c1", "data": {"name": "Changed"}})
        call("gcp_firestore_delete", {"collection": "customers", "doc_id": "c2"})
        call("gcp_firestore_set", {"collection": "customers/c1/orders", "doc_id": "o1", "data": {"total": 3}})
        call("gcp_gcs_put", {"bucket": "invoices", "name": "2026/01.txt", "content": "changed", "public": True})
        call("gcp_gcs_put", {"bucket": "invoices", "name": "new.txt", "content": "new"})
        call("gcp_gcs_delete", {"bucket": "invoices", "name": "raw.bin"})
        call("gcp_gcs_set_bucket_public", {"bucket": "site", "public": False})
        call("gcp_gcs_create_bucket", {"name": "extra-bucket"})
        call("gcp_gcs_put", {"bucket": "extra-bucket", "name": "x", "content": "x"})
        assert comp.dump() != start
        run.reset()
        assert comp.dump() == start
        # the seed's messages are published again by the starting snapshot
        assert len(call("gcp_pubsub_pull", {"subscription": "orders-worker"})) == 2
        assert call("gcp_gcs_get", {"bucket": "invoices", "name": "2026/01.txt"})["content"] == "January"
        call("gcp_gcs_delete_bucket", {"name": "invoices", "force": True})
        call("gcp_gcs_delete_bucket", {"name": "site"})
        run.reset()
        assert comp.dump() == start
        later = comp.snapshot()
        call("gcp_pubsub_publish", {"topic": "orders", "message": "later"})
        comp.restore(later)
        assert call("gcp_pubsub_pull", {"subscription": "orders-audit"}) == []  # backlogs are emptied
        assert comp.dump() == start


def test_restore_writes_nothing_when_nothing_changed(standins):
    states, endpoints = standins
    env = Env.builder("g").with_(GCP(endpoints=endpoints, seed={k: v for k, v in SEED.items() if k != "topics"})).build()
    with env.run() as run:
        before = {s: len(states[s]["requests"]) for s in ("gcs", "firestore")}
        run.reset()
        writes = [r for s in ("gcs", "firestore") for r in states[s]["requests"][before[s]:]
                  if r[0] in ("PATCH", "DELETE") or "/upload/" in r[1] or (r[0] == "POST" and r[1].endswith("/b"))]
        assert writes == []


def test_conformance_with_stand_ins(standins):
    _, endpoints = standins
    assert conformance(GCP(endpoints=endpoints), examples=[
        ("pubsub_create_topic", {"name": "topic1"}), ("gcs_create_bucket", {"name": "bk1", "public": True}),
        ("firestore_set", {"collection": "c", "doc_id": "d", "data": {"a": 1}}), ("gcs_list_buckets", {})]).ok


def test_bad_seed_and_deepcopy(standins):
    _, endpoints = standins
    with pytest.raises(ValueError, match="seed keys"):
        Env.builder("g").with_(GCP(endpoints=endpoints, seed={"vms": {}})).build().run().start()
    with Env.builder("g").with_(GCP(services=["gcs"], endpoints=endpoints)).build().run() as run:
        clone = copy.deepcopy(run.components["gcp"])
        assert not clone.running and clone.environ() == {}
        assert set(run.environ()) >= {"STORAGE_EMULATOR_HOST"} and "PUBSUB_EMULATOR_HOST" not in run.environ()


# -- starting the emulators: commands, gcloud, fake-gcs-server, Docker -------------------------------------------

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


def _gone(url: str) -> bool:
    try:
        _cloud.http("GET", url, timeout=1)
        return False
    except ServiceError:
        return True


def test_commands_run_local_emulators(bin_dir, tmp_path):
    cmds = {s: [sys.executable, HERE, "serve", s, "{port}"] for s in HANDLERS}
    with Env.builder("g").with_(GCP(commands=cmds, seed={"topics": {"t-one": []}})).build().run() as run:
        comp = run.components["gcp"]
        assert comp.describe()[0] == "emulators: pubsub (local), firestore (local), gcs (local)"
        assert run.call("gcp_pubsub_list_topics") == ["t-one"]
        urls = [comp.url(s) for s in HANDLERS]
    assert all(_gone(u) for u in urls)
    bad = {"pubsub": [sys.executable, "-c", "import sys; sys.stderr.write('no java'); sys.exit(1)"]}
    with pytest.raises(ServiceError, match="no java"):
        Env.builder("g").with_(GCP(services=["pubsub"], commands=bad, startup_timeout=5)).build().run().start()
    with pytest.raises(ServiceError, match="Couldn't start"):
        Env.builder("g").with_(GCP(services=["pubsub"], commands={"pubsub": ["/no/such/emulator"]})).build().run().start()


def test_gcloud_and_fake_gcs_server_on_path(bin_dir, tmp_path):
    _script(bin_dir / "gcloud", f"""
        import re, subprocess, sys
        args = sys.argv[1:]
        port = re.search(r"--host-port=127.0.0.1:(\\d+)", " ".join(args)).group(1)
        service = "pubsub" if "pubsub" in args else "firestore"
        # like gcloud: the emulator itself (Java) is a child process
        sys.exit(subprocess.Popen([{sys.executable!r}, {HERE!r}, "serve", service, port, *args]).wait())
    """)
    _script(bin_dir / "fake-gcs-server", f"""
        import os, sys
        args = sys.argv[1:]
        port = args[args.index("-port") + 1]
        os.execv({sys.executable!r}, [{sys.executable!r}, {HERE!r}, "serve", "gcs", port, *args])
    """)
    with Env.builder("g").with_(GCP(project="my-sim-project", backend="local")).build().run() as run:
        comp = run.components["gcp"]
        assert comp.describe()[0] == "emulators: pubsub (local), firestore (local), gcs (local)"
        run.call("gcp_firestore_set", {"collection": "c", "doc_id": "d", "data": {}})
        urls = [comp.url(s) for s in HANDLERS]
        public = comp.agent_url("gcs").rsplit(":", 1)[1]  # fake-gcs-server hands out the recording proxy's URLs
    assert all(_gone(u) for u in urls), "a gcloud child process outlived the run"
    logged = [json.loads(x) for x in (tmp_path / "args.log").read_text().splitlines()]
    flat = [" ".join(a) for a in logged]
    assert any("beta emulators pubsub start --project=my-sim-project --host-port=127.0.0.1:" in f for f in flat)
    assert any("emulators firestore start --project=my-sim-project" in f for f in flat)
    gcs = next(a for a in logged if a[1] == "gcs")
    assert f"-public-host 127.0.0.1:{public} -external-url http://127.0.0.1:{public}" in " ".join(gcs)
    assert "-backend memory" in " ".join(gcs)


def test_local_backend_needs_the_tools(bin_dir):
    with pytest.raises(ServiceError, match="needs gcloud"):
        Env.builder("g").with_(GCP(services=["pubsub"], backend="local")).build().run().start()
    with pytest.raises(ServiceError, match="needs fake-gcs-server"):
        Env.builder("g").with_(GCP(services=["gcs"], backend="local")).build().run().start()
    with pytest.raises(ServiceError, match="needs Docker"):
        Env.builder("g").with_(GCP(services=["firestore"])).build().run().start()


def test_docker_backend_uses_the_images_and_fills_ports(bin_dir, tmp_path):
    log, pids = tmp_path / "docker.log", tmp_path / "pids"
    _script(bin_dir / "docker", f"""
        import os, signal, subprocess, sys
        args = sys.argv[1:]
        open({str(log)!r}, "a").write(" ".join(args) + "\\n")
        if args[0] == "info":
            print("27.0")
        elif args[0] == "run":
            host = args[args.index("-p") + 1].split(":")[1]
            service = "pubsub" if "pubsub" in args else "firestore" if "firestore" in args else "gcs"
            p = subprocess.Popen([{sys.executable!r}, {HERE!r}, "serve", service, host], start_new_session=True,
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
    with Env.builder("g").with_(GCP(images={"gcs": "example/gcs:1"})).build().run() as run:
        comp = run.components["gcp"]
        assert comp.describe()[0] == "emulators: pubsub (docker), firestore (docker), gcs (docker)"
        run.call("gcp_gcs_create_bucket", {"name": "from-docker"})
        gcs_port = comp.agent_url("gcs").rsplit(":", 1)[1]
    text = log.read_text()
    assert (f"{gcpmod.EMULATORS_IMAGE} gcloud beta emulators pubsub start --project=sim-project "
            "--host-port=0.0.0.0:8085") in text
    assert f"{gcpmod.EMULATORS_IMAGE} gcloud emulators firestore start --project=sim-project" in text
    assert f"example/gcs:1 -scheme http -port 4443 -backend memory -public-host 127.0.0.1:{gcs_port}" in text
    assert text.count("rm -f agentfixture-") == 3


# -- shared plumbing ------------------------------------------------------------------------------------------

def test_error_details_and_http_helpers():
    d = _cloud.error_detail
    assert d('{"error":{"code":404,"message":"Topic not found","status":"NOT_FOUND"}}') == "NOT_FOUND: Topic not found"
    assert d('{"odata.error":{"code":"TableNotFound","message":{"value":"Nope\\nRequestId:1"}}}') == "TableNotFound: Nope"
    assert d("<Error><Code>BlobNotFound</Code><Message>Gone.\nRequestId:1</Message></Error>") == "BlobNotFound: Gone."
    assert d("<html>oops</html>") == "<html>oops</html>" and d("Not Found") == "Not Found"
    assert d('{"error": "plain"}') == "plain" and d("[1]") == "[1]" and d('{"other": 1}') == '{"other": 1}'
    assert d('{"error":{"code":"X","message":""}}') == "X"
    r = _cloud.Response(500, {}, b"boom")
    err = _cloud.tool_error(r, "doing it")
    assert err.code == "emulator_error" and err.message == "doing it: boom" and err.details == {"status": 500}
    assert _cloud.tool_error(_cloud.Response(400, {}, b""), "x").message == "x: HTTP 400"
    assert _cloud.endpoint_url("127.0.0.1:1/") == "http://127.0.0.1:1" and _cloud.host_port("http://h:1/x") == "h:1"
    assert _cloud.which(None) is None and _cloud.which(["a", "b"]) == ["a", "b"]
    with pytest.raises(ServiceError, match="didn't answer"):
        _cloud.wait_http(f"http://127.0.0.1:{free_port()}/", timeout=0.3)


def test_session_process_kills_its_whole_group(tmp_path):
    marker = tmp_path / "child.pid"
    p = _cloud.SessionProcess([sys.executable, "-c", textwrap.dedent(f"""
        import subprocess, sys, time
        c = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
        open({str(marker)!r}, "w").write(str(c.pid))
        subprocess.run([sys.executable, {LISTEN!r}, sys.argv[1]])
    """), "{port}"], log=str(tmp_path / "log"), timeout=10)
    with p:
        assert p.start() is p
        for _ in range(50):
            if marker.exists() and marker.read_text():
                break
            time.sleep(0.1)
        child = int(marker.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        res = subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True, text=True)
        if res.stdout.strip().startswith("Z") or not res.stdout.strip():
            break
        time.sleep(0.1)
    else:
        pytest.fail("a child that ignored SIGTERM survived stop()")
    p.stop()
    assert _cloud.SessionProcess(["x"])._stderr() == ""


def test_lazy_exports():
    import agentfixture.adapters as adapters

    assert adapters.GCP is GCP and adapters.Azure.__name__ == "Azure"
    with pytest.raises(AttributeError):
        _ = adapters.Nope
