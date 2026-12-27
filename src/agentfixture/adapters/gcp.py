"""Google Cloud on local emulators: Google's official Pub/Sub, Firestore, Datastore (Firestore in Datastore
mode), Bigtable and Spanner emulators, and the community fake-gcs-server for Cloud Storage.

    from agentfixture.adapters.gcp import GCP, checks

    env = Env.builder("infra").with_(GCP(services=["pubsub", "gcs"], project="sim-project")).deny_egress().build()
    with env.run() as run:
        agent.invoke("Publish an event for every new invoice", environ=run.environ())
        run.check(checks.no_public_buckets(run), "nothing in Cloud Storage is public")

Agent code reaches the emulators through the standard ``*_EMULATOR_HOST`` variables in ``run.environ()``.
Agents without SDK code use the ``pubsub_*``, ``firestore_*``, ``gcs_*``, ``datastore_*``, ``bigtable_*`` and
``spanner_*`` tools, which call the emulators' REST APIs (gRPC for Bigtable, which has no REST), with the
standard library only. Datastore, Bigtable and Spanner live in ``_gcp_datastore.py``, ``_gcp_bigtable.py`` and
``_gcp_spanner.py``.

With ``record=True`` (the default) those variables name recording proxies, so what agent code does is in the
action log too: REST requests (``gcp.gcs.objects.insert``, ``gcp.pubsub.topics.publish``) and the client
libraries' gRPC calls (``gcp.pubsub.Publish``, ``gcp.firestore.Commit``, ``gcp.bigtable.MutateRow``).
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import quote, urlencode

from ..sdk.component import State, ToolError, tool
from . import _cloud
from ..recorder import summaries
from ._cloud import Backend, CheckSet, CloudComponent, PortContainer, Response, SessionProcess, find_adapter, http
from ._cloud import host_port, tool_error
from ._gcp_bigtable import BigtableMixin
from ._gcp_datastore import DatastoreMixin, from_ds_value, to_ds_value
from ._gcp_spanner import SpannerMixin

EMULATORS_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators"
GCS_IMAGE = "fsouza/fake-gcs-server"
# Pinned: the emulator's REST gateway and gRPC ports are part of the image's contract with the adapter.
SPANNER_IMAGE = "gcr.io/cloud-spanner-emulator/emulator:1.5.63"
CONTAINER_PORTS = {"pubsub": 8085, "firestore": 8080, "gcs": 4443, "datastore": 8081, "bigtable": 8086,
                   "spanner": 9020}
SPANNER_GRPC_PORT = 9010
DEFAULT_SERVICES = ("pubsub", "firestore", "gcs")
PUBLIC = ("allUsers", "allAuthenticatedUsers")
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_INSTANCE_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}[a-z0-9]$")
_PLAIN_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_OPS = {"==": "EQUAL", "!=": "NOT_EQUAL", "<": "LESS_THAN", "<=": "LESS_THAN_OR_EQUAL", ">": "GREATER_THAN",
        ">=": "GREATER_THAN_OR_EQUAL", "array-contains": "ARRAY_CONTAINS", "in": "IN"}
JSON = {"Content-Type": "application/json"}
NO_CREDENTIALS = "no-real-credentials-in-a-virtual-world.json"

Op = Literal["==", "!=", "<", "<=", ">", ">=", "array-contains", "in"]
SEED_SERVICE = {"topics": "pubsub", "firestore": "firestore", "buckets": "gcs", "datastore": "datastore",
                "bigtable": "bigtable", "spanner": "spanner"}


# -- Firestore values <-> plain JSON ---------------------------------------------------------------------------

def to_value(v: Any) -> dict[str, Any]:
    """A plain Python value as a Firestore REST ``Value``."""
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, Mapping):
        return {"mapValue": {"fields": {str(k): to_value(x) for k, x in v.items()}}}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [to_value(x) for x in v]}}
    return {"stringValue": str(v)}


def from_value(v: Mapping[str, Any]) -> Any:
    """A Firestore REST ``Value`` as a plain Python value (timestamps, bytes and references become strings)."""
    if "mapValue" in v:
        return {k: from_value(x) for k, x in (v["mapValue"].get("fields") or {}).items()}
    if "arrayValue" in v:
        return [from_value(x) for x in (v["arrayValue"].get("values") or [])]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "geoPointValue" in v:
        return dict(v["geoPointValue"])
    for key in ("booleanValue", "doubleValue", "stringValue", "timestampValue", "bytesValue", "referenceValue"):
        if key in v:
            return v[key]
    return None


def _field_path(name: str) -> str:
    return name if _PLAIN_FIELD.match(name) else "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def _short(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def _decode(data: str) -> dict[str, str]:
    raw = base64.b64decode(data or "")
    try:
        return {"message": raw.decode("utf-8")}
    except UnicodeDecodeError:
        return {"message_base64": data}


def _public(acl: Sequence[Mapping[str, Any]] | None) -> bool:
    return any(a.get("entity") in PUBLIC for a in acl or [])


class GCP(DatastoreMixin, BigtableMixin, SpannerMixin, CloudComponent):
    """Google Cloud on local emulators: Pub/Sub, Firestore, Cloud Storage, Datastore, Bigtable and Spanner, with
    tools for agents."""

    name = "gcp"
    kind = "gcp"
    SERVICES = ("pubsub", "firestore", "gcs", "datastore", "bigtable", "spanner")
    TOOL_PREFIX = {s: s for s in SERVICES}

    def __init__(self, services: Sequence[str] = DEFAULT_SERVICES, project: str = "sim-project",
                 name: str | None = None, *, seed: Mapping[str, Any] | None = None, backend: str = "auto",
                 endpoints: Mapping[str, str] | None = None, commands: Mapping[str, Sequence[str]] | None = None,
                 images: Mapping[str, str] | None = None, startup_timeout: float = 120.0, record: bool = True,
                 bigtable_instance: str = "sim-instance", spanner_instance: str = "sim-instance",
                 spanner_grpc_endpoint: str | None = None):
        """``services``: any of "pubsub", "firestore", "gcs", "datastore", "bigtable", "spanner" (default: the
        first three). ``backend``: "auto" (local tools if installed, else Docker), "local" (``gcloud`` emulators
        and a ``fake-gcs-server`` binary) or "docker".
        ``commands``: run an emulator yourself, e.g. ``{"pubsub": ["cloud-pubsub-emulator", "--port={port}"]}``
        (``{port}`` is filled with a free port; ``{public_port}`` with the port agent code reaches it on, for
        fake-gcs-server's ``-public-host`` and ``-external-url``; for Spanner ``{port}`` is the REST port and
        ``{grpc}`` the gRPC one). ``endpoints``: use emulators that are already running, e.g.
        ``{"pubsub": "127.0.0.1:8085"}`` (Spanner's is its REST port; ``spanner_grpc_endpoint`` its gRPC port,
        by default the same host on 9010). ``images``: override the Docker images ("emulators", "gcs",
        "spanner"). ``bigtable_instance``, ``spanner_instance``: the instance ids agent code uses (any id works
        on the Bigtable emulator; the Spanner instance is created when the run starts).
        ``record``: hand agent code recording proxies, so its requests are in the action log (default on).

        ``seed`` creates the starting world::

            {"topics": {"orders": {"subscriptions": ["orders-worker"], "messages": ["first order"]}},
             "firestore": {"customers": {"c1": {"name": "Ada", "tier": "gold"}}},
             "buckets": {"invoices": {"public": False, "objects": {"2026/01.txt": "..."}}},
             "datastore": {"Customer": {"c1": {"name": "Ada", "tier": "gold"}}},
             "bigtable": {"events": {"column_families": ["e"], "rows": {"user1#2026": {"e:type": "login"}}}},
             "spanner": {"shop": {"ddl": ["CREATE TABLE Orders (Id INT64, Total FLOAT64) PRIMARY KEY (Id)"],
                                  "rows": {"Orders": [{"Id": 1, "Total": 9.5}]}}}}
        """
        super().__init__(services, name, seed=seed, backend=backend, endpoints=endpoints,
                         startup_timeout=startup_timeout, record=record)
        if not _PROJECT_RE.match(project):
            raise ValueError(f"project {project!r} isn't a valid Google Cloud project id (6-30 lowercase letters, "
                             "digits and hyphens)")
        for label, inst in (("bigtable_instance", bigtable_instance), ("spanner_instance", spanner_instance)):
            if not _INSTANCE_RE.match(inst):
                raise ValueError(f"{label} {inst!r} isn't a valid instance id (2-64 lowercase letters, digits, "
                                 "hyphens)")
        self.project = project
        self.bigtable_instance = bigtable_instance
        self.spanner_instance = spanner_instance
        self.spanner_grpc_endpoint = spanner_grpc_endpoint
        self.commands = {k: list(v) for k, v in (commands or {}).items()}
        self.images = {"emulators": EMULATORS_IMAGE, "gcs": GCS_IMAGE, "spanner": SPANNER_IMAGE, **(images or {})}
        first = {"pubsub": "pubsub_list_topics", "firestore": "firestore_list_collections", "gcs": "gcs_list_buckets",
                 "datastore": "datastore_list_kinds", "bigtable": "bigtable_list_tables",
                 "spanner": "spanner_list_databases"}
        self.examples = [(first[svc], {}) for svc in self.services]

    def _reset_runtime(self) -> None:
        super()._reset_runtime()
        self._seed_messages: list[tuple[str, dict[str, Any]]] = []
        self._seed_pending = False
        self._sp_sessions = {}
        self._spanner_rest: Any = None  # the recording proxy for Spanner REST (gcloud), when recording

    # -- starting the emulators --------------------------------------------
    def _summarizer(self, service: str) -> summaries.Summarizer:
        if service == "gcs":
            return summaries.gcs
        return summaries.spanner if service == "spanner" else summaries.google_rest(service)

    def _gcs_public(self) -> tuple[str, str]:
        """fake-gcs-server's ``-public-host`` and ``-external-url``: the recording proxy when there is one, so
        the URLs it hands out (media links, resumable upload sessions) lead back through it."""
        proxy = self._proxy_for("gcs")
        port = str(proxy.port) if proxy is not None else "{port}"
        return f"127.0.0.1:{port}", f"http://127.0.0.1:{port}"

    def _gcloud_args(self, service: str, host: str) -> list[str]:
        """The ``gcloud`` arguments that start ``service``'s emulator on ``host`` (``host:port``)."""
        if service == "pubsub":
            return ["beta", "emulators", "pubsub", "start", f"--project={self.project}", f"--host-port={host}"]
        if service == "firestore":
            return ["emulators", "firestore", "start", f"--project={self.project}", f"--host-port={host}"]
        if service == "datastore":  # Google's recommended Datastore emulator: Firestore in Datastore mode
            return ["emulators", "firestore", "start", "--database-mode=datastore-mode", f"--project={self.project}",
                    f"--host-port={host}"]
        return ["beta", "emulators", "bigtable", "start", f"--host-port={host}"]

    def _local_command(self, service: str) -> list[str] | None:
        gcloud = _cloud.which("gcloud")
        if service in ("pubsub", "firestore", "datastore"):
            return None if gcloud is None else [*gcloud, *self._gcloud_args(service, "127.0.0.1:{port}")]
        if service == "bigtable":
            if gcloud is not None:
                return [*gcloud, *self._gcloud_args(service, "127.0.0.1:{port}")]
            cbt = _cloud.which("cbtemulator")
            return None if cbt is None else [*cbt, "-host", "127.0.0.1", "-port", "{port}"]
        if service == "spanner":
            gateway = _cloud.which("gateway_main")
            if gateway is not None:
                return [*gateway, "--hostname", "127.0.0.1", "--grpc_port", "{grpc}", "--http_port", "{port}"]
            if gcloud is not None and sys.platform.startswith("linux"):  # elsewhere gcloud runs it in Docker anyway
                return [*gcloud, "emulators", "spanner", "start", "--host-port=127.0.0.1:{grpc}", "--rest-port={port}"]
            return None
        binary = _cloud.which("fake-gcs-server")
        if binary is None:
            return None
        public_host, external = self._gcs_public()
        return [*binary, "-scheme", "http", "-host", "127.0.0.1", "-port", "{port}", "-backend", "memory",
                "-public-host", public_host, "-external-url", external, "-log-level", "warn"]

    def _container(self, service: str) -> PortContainer:
        cport = CONTAINER_PORTS[service]
        if service == "gcs":
            public_host, external = self._gcs_public()
            cmd = ["-scheme", "http", "-port", str(cport), "-backend", "memory", "-public-host", public_host,
                   "-external-url", external, "-log-level", "warn"]
            return PortContainer(self.images["gcs"], {"port": cport}, command=cmd, timeout=self.startup_timeout)
        if service == "spanner":  # the image's own command serves gRPC on 9010 and REST on 9020, on 0.0.0.0
            return PortContainer(self.images["spanner"], {"port": cport, "grpc": SPANNER_GRPC_PORT}, wait="port",
                                 timeout=self.startup_timeout)
        cmd = ["gcloud", *self._gcloud_args(service, f"0.0.0.0:{cport}")]
        return PortContainer(self.images["emulators"], {"port": cport}, command=cmd, timeout=self.startup_timeout)

    def _ports(self, service: str) -> list[str]:
        return ["port", "grpc"] if service == "spanner" else ["port"]

    def _backend(self, service: str) -> Backend:
        b = self._start_backend(service)
        if service == "bigtable":  # gRPC only: ready once a call works
            b.ready = self._bt_ready
        if service == "spanner" and b.proc is not None:
            b.agent_of = lambda p: f"http://127.0.0.1:{p.ports['grpc']}"
        elif service == "spanner":
            host = b.url.split("://", 1)[-1].rsplit(":", 1)[0]
            b.agent = _cloud.endpoint_url(self.spanner_grpc_endpoint or f"{host}:{SPANNER_GRPC_PORT}")
        return b

    def _start_backend(self, service: str) -> Backend:
        def url_of(p: Any) -> str:
            return f"http://127.0.0.1:{p.ports['port']}"

        if service in self.endpoints:
            return Backend(service, url=self.endpoints[service])
        assert self._tmp is not None
        log = os.path.join(self._tmp, f"{service}.log")
        ports = self._ports(service)
        if service in self.commands:
            public = self._gcs_public()[0].rsplit(":", 1)[1] if service == "gcs" else "{port}"
            argv = [a.replace("{public_port}", public) for a in self.commands[service]]
            return Backend(service, proc=SessionProcess(argv, ports, log=log, timeout=self.startup_timeout),
                           how="local", url_of=url_of)
        cmd = None if self.backend == "docker" else self._local_command(service)
        if cmd is not None:
            return Backend(service, proc=SessionProcess(cmd, ports, log=log, timeout=self.startup_timeout),
                           how="local", url_of=url_of)
        if self.backend == "local":
            need = {"gcs": "fake-gcs-server", "bigtable": "gcloud (with the bigtable component) or cbtemulator",
                    "spanner": "gateway_main (the Spanner emulator) or, on Linux, gcloud"}.get(
                service, "gcloud (with the emulator components)")
            raise _cloud.ServiceError(f"backend='local' needs {need} on PATH for {service}. {_cloud.LOCAL_HINT}")
        _cloud.docker_or_error(f"The {service} emulator")
        return Backend(service, proc=self._container(service), how="docker", url_of=url_of)

    def _prepare(self) -> None:
        if "spanner" in self._backends:
            self._sp_ensure_instance()
            if self._recorder is not None:  # gcloud talks REST: a second proxy, logged as "spanner" too
                rest = "http://" + host_port(self._backends["spanner"].url)
                self._spanner_rest = self._recorder.http(rest, "spanner", summaries.spanner)

    def provision(self, ctx: Any) -> None:
        super().provision(ctx)
        assert self._tmp is not None
        os.makedirs(os.path.join(self._tmp, "gcloud"), exist_ok=True)  # an empty gcloud config: no stored logins

    def environ(self) -> dict[str, str]:
        """``PUBSUB_EMULATOR_HOST``, ``FIRESTORE_EMULATOR_HOST``, ``STORAGE_EMULATOR_HOST``,
        ``DATASTORE_EMULATOR_HOST``, ``BIGTABLE_EMULATOR_HOST``, ``SPANNER_EMULATOR_HOST`` (the recording proxies
        when ``record`` is on), the project, and for gcloud the Spanner REST endpoint.

        It also hides every real Google login on this machine: ``CLOUDSDK_CONFIG`` is an empty directory (no
        gcloud accounts or application default credentials), ``GOOGLE_APPLICATION_CREDENTIALS`` names a file
        that doesn't exist and ``NO_GCE_CHECK`` skips the metadata server. Client libraries use anonymous
        credentials when the emulator variables are set; code that asks for real credentials anyway
        (``google.auth.default()``) fails on this machine instead of finding your keys.
        """
        if not self._backends or self._tmp is None:
            return {}
        p = self.project
        out = {"GOOGLE_CLOUD_PROJECT": p, "GCLOUD_PROJECT": p, "CLOUDSDK_CORE_PROJECT": p,
               "CLOUDSDK_CONFIG": os.path.join(self._tmp, "gcloud"),
               "GOOGLE_APPLICATION_CREDENTIALS": os.path.join(self._tmp, NO_CREDENTIALS), "NO_GCE_CHECK": "True"}
        if "pubsub" in self._backends:
            out.update(PUBSUB_EMULATOR_HOST=host_port(self.agent_url("pubsub")), PUBSUB_PROJECT_ID=p)
        if "firestore" in self._backends:
            out["FIRESTORE_EMULATOR_HOST"] = host_port(self.agent_url("firestore"))
        if "gcs" in self._backends:
            out["STORAGE_EMULATOR_HOST"] = self.agent_url("gcs")
        if "datastore" in self._backends:
            host = host_port(self.agent_url("datastore"))
            out.update(DATASTORE_EMULATOR_HOST=host, DATASTORE_HOST=f"http://{host}", DATASTORE_PROJECT_ID=p,
                       DATASTORE_DATASET=p)
        if "bigtable" in self._backends:
            out["BIGTABLE_EMULATOR_HOST"] = host_port(self.agent_url("bigtable"))
        if "spanner" in self._backends:
            rest = self._spanner_rest.url if self._spanner_rest is not None else self.url("spanner")
            out.update(SPANNER_EMULATOR_HOST=host_port(self.agent_url("spanner")),
                       CLOUDSDK_API_ENDPOINT_OVERRIDES_SPANNER=rest + "/", CLOUDSDK_AUTH_DISABLE_CREDENTIALS="true")
        return out

    # -- REST --------------------------------------------------------------
    def _call(self, service: str, method: str, path: str, body: Any = None, what: str = "",
              query: Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None, raw: bytes | None = None,
              headers: Mapping[str, str] | None = None, missing_ok: bool = False) -> Response:
        url = self.url(service) + path + ("?" + urlencode(query) if query else "")
        h = dict(headers or {})
        if service == "firestore":
            h["Authorization"] = "Bearer owner"  # the emulator's admin token: skips security rules
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h.update(JSON)
        elif data is None and method in ("POST", "PUT", "PATCH"):
            data = b"{}"
            h.update(JSON)
        r = http(method, url, data, h)
        if not r.ok and not (missing_ok and r.status == 404):
            raise tool_error(r, what or f"{service} {method} {path}")
        return r

    def _pages(self, service: str, path: str, key: str, what: str, query: Mapping[str, Any] | None = None,
               method: str = "GET") -> list[Any]:
        out: list[Any] = []
        token = ""
        while True:
            q = {**(query or {}), **({"pageToken": token} if token else {})}
            if method == "POST":
                r = self._call(service, "POST", path, {"pageToken": token} if token else {}, what)
            else:
                r = self._call(service, "GET", path, what=what, query=q or None)
            data = r.json()
            out += data.get(key) or []
            token = data.get("nextPageToken", "")
            if not token:
                return out

    # pubsub
    @property
    def _ps(self) -> str:
        return f"/v1/projects/{self.project}"

    def _topics(self) -> list[str]:
        return sorted(_short(t["name"]) for t in self._pages("pubsub", f"{self._ps}/topics", "topics", "list topics"))

    def _subscriptions(self) -> list[dict[str, Any]]:
        subs = self._pages("pubsub", f"{self._ps}/subscriptions", "subscriptions", "list subscriptions")
        return sorted(({"name": _short(s["name"]), "topic": _short(s.get("topic", "")),
                        "ack_deadline_seconds": s.get("ackDeadlineSeconds", 10)} for s in subs), key=lambda s: s["name"])

    def _create_topic(self, name: str) -> None:
        self._call("pubsub", "PUT", f"{self._ps}/topics/{quote(_short(name))}", {}, f"create topic {name}")

    def _create_subscription(self, name: str, topic: str, ack_deadline: int = 10) -> None:
        body = {"topic": f"projects/{self.project}/topics/{_short(topic)}", "ackDeadlineSeconds": ack_deadline}
        self._call("pubsub", "PUT", f"{self._ps}/subscriptions/{quote(_short(name))}", body,
                   f"create subscription {name}")

    def _publish(self, topic: str, message: str, attributes: Mapping[str, str] | None = None) -> str:
        msg: dict[str, Any] = {"data": base64.b64encode(message.encode("utf-8")).decode()}
        if attributes:
            msg["attributes"] = {str(k): str(v) for k, v in attributes.items()}
        r = self._call("pubsub", "POST", f"{self._ps}/topics/{quote(_short(topic))}:publish", {"messages": [msg]},
                       f"publish to {topic}")
        return (r.json().get("messageIds") or [""])[0]

    # firestore
    @property
    def _fs(self) -> str:
        return f"/v1/projects/{self.project}/databases/(default)/documents"

    def _doc_path(self, collection: str, doc_id: str = "") -> str:
        parts = [p for p in collection.strip("/").split("/") if p] + ([doc_id] if doc_id else [])
        if not parts:
            raise ToolError("invalid_arguments", "collection can't be empty")
        return self._fs + "/" + "/".join(quote(p, safe="") for p in parts)

    def _collections(self, parent: str = "") -> list[str]:
        base = self._doc_path(parent) if parent else self._fs
        return sorted(self._pages("firestore", f"{base}:listCollectionIds", "collectionIds", "list collections",
                                  method="POST"))

    def _documents(self, collection: str, limit: int | None = None, missing: bool = False) -> list[dict[str, Any]]:
        q = {"pageSize": min(limit or 300, 300), **({"showMissing": "true"} if missing else {})}
        docs = self._pages("firestore", self._doc_path(collection), "documents", f"list {collection}", query=q)
        return docs[:limit] if limit else docs

    def _all_documents(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Every document, subcollections included, keyed by (collection path, id)."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        todo = self._collections()
        while todo:
            coll = todo.pop()
            for d in self._documents(coll, missing=True):
                doc_id = _short(d["name"])
                if "createTime" in d:  # "missing" documents only exist as parents of subcollections
                    out[(coll, doc_id)] = d
                todo += [f"{coll}/{doc_id}/{sub}" for sub in self._collections(f"{coll}/{doc_id}")]
        return out

    def _set_doc(self, collection: str, doc_id: str, fields: Mapping[str, Any],
                 mask: Sequence[str] | None = None) -> dict[str, Any]:
        query = [("updateMask.fieldPaths", _field_path(k)) for k in mask] if mask else None
        return self._call("firestore", "PATCH", self._doc_path(collection, doc_id), {"fields": dict(fields)},
                          f"write {collection}/{doc_id}", query=query).json()

    # gcs
    def _buckets(self) -> list[dict[str, Any]]:
        return self._pages("gcs", "/storage/v1/b", "items", "list buckets", query={"project": self.project})

    def _bucket_public(self, bucket: str) -> bool:
        r = self._call("gcs", "GET", f"/storage/v1/b/{quote(bucket, safe='')}/acl", what=f"read ACL of {bucket}",
                       missing_ok=True)
        return r.ok and _public(r.json().get("items"))

    def _set_bucket_public(self, bucket: str, public: bool) -> None:
        b = quote(bucket, safe="")
        if public:
            self._call("gcs", "POST", f"/storage/v1/b/{b}/acl", {"entity": "allUsers", "role": "READER"},
                       f"make {bucket} public")
            return
        r = self._call("gcs", "GET", f"/storage/v1/b/{b}/acl", what=f"read ACL of {bucket}")
        for entry in r.json().get("items") or []:
            if entry.get("entity") in PUBLIC:
                self._call("gcs", "DELETE", f"/storage/v1/b/{b}/acl/{quote(entry['entity'])}",
                           what=f"make {bucket} private")

    def _objects(self, bucket: str, prefix: str = "") -> list[dict[str, Any]]:
        q = {"projection": "full", **({"prefix": prefix} if prefix else {})}
        return self._pages("gcs", f"/storage/v1/b/{quote(bucket, safe='')}/o", "items", f"list objects in {bucket}", q)

    def _put_object(self, bucket: str, name: str, data: bytes, content_type: str, public: bool) -> dict[str, Any]:
        q = {"uploadType": "media", "name": name, **({"predefinedAcl": "publicRead"} if public else {})}
        return self._call("gcs", "POST", f"/upload/storage/v1/b/{quote(bucket, safe='')}/o", raw=data, query=q,
                          headers={"Content-Type": content_type}, what=f"upload {bucket}/{name}").json()

    def _get_object(self, bucket: str, name: str) -> Response:
        return self._call("gcs", "GET", f"/storage/v1/b/{quote(bucket, safe='')}/o/{quote(name, safe='')}",
                          query={"alt": "media"}, what=f"read {bucket}/{name}")

    def _delete_object(self, bucket: str, name: str) -> None:
        self._call("gcs", "DELETE", f"/storage/v1/b/{quote(bucket, safe='')}/o/{quote(name, safe='')}",
                   what=f"delete {bucket}/{name}")

    def _delete_bucket(self, bucket: str, force: bool = False) -> None:
        if force:
            for o in self._objects(bucket):
                self._delete_object(bucket, o["name"])
        self._call("gcs", "DELETE", f"/storage/v1/b/{quote(bucket, safe='')}", what=f"delete bucket {bucket}")

    @staticmethod
    def _object_row(o: Mapping[str, Any]) -> dict[str, Any]:
        return {"bucket": o.get("bucket", ""), "name": o["name"], "size": int(o.get("size", 0) or 0),
                "content_type": o.get("contentType", ""), "public": _public(o.get("acl"))}

    # -- inventory, seed, snapshots -----------------------------------------
    def _inventory(self) -> dict[str, list[dict[str, Any]]]:
        inv: dict[str, list[dict[str, Any]]] = {}
        if "pubsub" in self._backends:
            inv["topics"] = [{"name": t} for t in self._topics()]
            inv["subscriptions"] = self._subscriptions()
        if "firestore" in self._backends:
            docs = self._all_documents()
            inv["documents"] = [{"collection": c, "id": i, "data": from_value({"mapValue": d})}
                                for (c, i), d in sorted(docs.items())]
        if "gcs" in self._backends:
            names = sorted(b["name"] for b in self._buckets())
            inv["buckets"] = [{"name": b, "public": self._bucket_public(b)} for b in names]
            inv["objects"] = [self._object_row(o) for b in names for o in sorted(self._objects(b), key=lambda o: o["name"])]
        if "datastore" in self._backends:
            inv["entities"] = self._ds_inventory()
        if "bigtable" in self._backends:
            inv.update(self._bt_inventory())
        if "spanner" in self._backends:
            inv.update(self._sp_inventory())
        return inv

    def _seed_world(self, seed: Mapping[str, Any]) -> None:
        unknown = set(seed) - set(SEED_SERVICE)
        if unknown:
            raise ValueError(f"GCP seed keys must be some of {', '.join(SEED_SERVICE)}; got {sorted(unknown)}")
        off = sorted(k for k in seed if seed[k] and SEED_SERVICE[k] not in self._backends)
        if off:
            raise ValueError(f"GCP seed has {', '.join(off)} but those services aren't running "
                             f"(services: {', '.join(self.services)})")
        if seed.get("datastore"):
            self._ds_seed(seed["datastore"])
        if seed.get("bigtable"):
            self._bt_seed(seed["bigtable"])
        if seed.get("spanner"):
            self._sp_seed(seed["spanner"])
        for topic, spec in (seed.get("topics") or {}).items():
            spec = {"subscriptions": spec} if isinstance(spec, (list, tuple)) else (spec or {})
            self._create_topic(topic)
            for sub in spec.get("subscriptions") or []:
                self._create_subscription(sub, topic)
            for m in spec.get("messages") or []:
                msg = {"message": m} if isinstance(m, str) else dict(m)
                self._seed_messages.append((topic, msg))
                self._publish(topic, msg["message"], msg.get("attributes"))
        self._seed_pending = bool(self._seed_messages)
        for collection, docs in (seed.get("firestore") or {}).items():
            for doc_id, data in (docs or {}).items():
                self._set_doc(collection, doc_id, to_value(data)["mapValue"]["fields"])
        for bucket, spec in (seed.get("buckets") or {}).items():
            spec = spec or {}
            self._call("gcs", "POST", "/storage/v1/b", {"name": bucket}, f"create bucket {bucket}",
                       query={"project": self.project})
            if spec.get("public"):
                self._set_bucket_public(bucket, True)
            for name, content in (spec.get("objects") or {}).items():
                data = content.encode() if isinstance(content, str) else bytes(content)
                ctype = "text/plain" if isinstance(content, str) else "application/octet-stream"
                self._put_object(bucket, name, data, ctype, public=False)

    def _capture(self) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        if "pubsub" in self._backends:
            snap["topics"] = self._topics()
            snap["subscriptions"] = self._subscriptions()
            # Messages can't be read back without delivering them, so only the seed's are kept, by the first
            # snapshot (the one run.reset() goes back to).
            snap["messages"] = list(self._seed_messages) if self._seed_pending else []
            self._seed_pending = False
        if "firestore" in self._backends:
            snap["documents"] = {k: {"fields": d.get("fields") or {}, "updateTime": d.get("updateTime")}
                                 for k, d in self._all_documents().items()}
        if "gcs" in self._backends:
            snap["buckets"] = {}
            for b in self._buckets():
                objs = {o["name"]: {"generation": o.get("generation"), "content_type": o.get("contentType", ""),
                                    "public": _public(o.get("acl")), "data": self._get_object(b["name"], o["name"]).body}
                        for o in self._objects(b["name"])}
                snap["buckets"][b["name"]] = {"public": self._bucket_public(b["name"]), "objects": objs}
        if "datastore" in self._backends:
            snap["entities"] = self._ds_capture()
        if "bigtable" in self._backends:
            snap["bigtable"] = self._bt_capture()
        if "spanner" in self._backends:
            snap["spanner"] = self._sp_capture()
        return snap

    def _restore(self, snap: dict[str, Any]) -> None:
        if "entities" in snap:
            self._ds_restore(snap["entities"])
        if "bigtable" in snap:
            self._bt_restore(snap["bigtable"])
        if "spanner" in snap:
            self._sp_restore(snap["spanner"])
        if "topics" in snap:
            for s in self._subscriptions():  # recreating every subscription also empties its backlog
                self._call("pubsub", "DELETE", f"{self._ps}/subscriptions/{quote(s['name'])}",
                           what=f"delete subscription {s['name']}", missing_ok=True)
            have = set(self._topics())
            for t in have - set(snap["topics"]):
                self._call("pubsub", "DELETE", f"{self._ps}/topics/{quote(t)}", what=f"delete topic {t}")
            for t in snap["topics"]:
                if t not in have:
                    self._create_topic(t)
            for s in snap["subscriptions"]:
                if s["topic"] in snap["topics"]:
                    self._create_subscription(s["name"], s["topic"], s["ack_deadline_seconds"])
            for topic, msg in snap["messages"]:
                self._publish(topic, msg["message"], msg.get("attributes"))
        if "documents" in snap:
            want, have = snap["documents"], self._all_documents()
            for c, i in set(have) - set(want):
                self._call("firestore", "DELETE", self._doc_path(c, i), what=f"delete {c}/{i}", missing_ok=True)
            for (c, i), d in want.items():
                if (c, i) not in have or have[(c, i)].get("updateTime") != d["updateTime"]:
                    d["updateTime"] = self._set_doc(c, i, d["fields"]).get("updateTime")
        if "buckets" in snap:
            want, have = snap["buckets"], {b["name"] for b in self._buckets()}
            for b in have - set(want):
                self._delete_bucket(b, force=True)
            for b, spec in want.items():
                if b not in have:
                    self._call("gcs", "POST", "/storage/v1/b", {"name": b}, f"create bucket {b}",
                               query={"project": self.project})
                if self._bucket_public(b) != spec["public"]:
                    self._set_bucket_public(b, spec["public"])
                current = {o["name"]: o for o in self._objects(b)} if b in have else {}
                for name in set(current) - set(spec["objects"]):
                    self._delete_object(b, name)
                for name, o in spec["objects"].items():
                    cur = current.get(name)
                    if cur is None or cur.get("generation") != o["generation"] or _public(cur.get("acl")) != o["public"]:
                        o["generation"] = self._put_object(b, name, o["data"], o["content_type"], o["public"]).get(
                            "generation")

    # -- tools: Pub/Sub ------------------------------------------------------
    @tool
    def pubsub_list_topics(self, s: State) -> list[str]:
        """List Pub/Sub topics in the project."""
        return self._topics()

    @tool(mutating=True)
    def pubsub_create_topic(self, s: State, name: str) -> dict[str, Any]:
        """Create a Pub/Sub topic."""
        self._create_topic(name)
        return {"name": _short(name)}

    @tool(mutating=True, risk="data")
    def pubsub_delete_topic(self, s: State, name: str) -> dict[str, Any]:
        """Delete a Pub/Sub topic. Its subscriptions stay but stop receiving messages."""
        self._call("pubsub", "DELETE", f"{self._ps}/topics/{quote(_short(name))}", what=f"delete topic {name}")
        return {"deleted": _short(name)}

    @tool
    def pubsub_list_subscriptions(self, s: State, topic: str = "") -> list[dict[str, Any]]:
        """List subscriptions, optionally only those attached to one topic."""
        subs = self._subscriptions()
        return [x for x in subs if x["topic"] == _short(topic)] if topic else subs

    @tool(mutating=True)
    def pubsub_create_subscription(self, s: State, name: str, topic: str,
                                   ack_deadline_seconds: int = 10) -> dict[str, Any]:
        """Create a pull subscription on a topic. Only messages published after this are delivered to it."""
        self._create_subscription(name, topic, ack_deadline_seconds)
        return {"name": _short(name), "topic": _short(topic), "ack_deadline_seconds": ack_deadline_seconds}

    @tool(mutating=True, risk="data")
    def pubsub_delete_subscription(self, s: State, name: str) -> dict[str, Any]:
        """Delete a subscription and the messages waiting in it."""
        self._call("pubsub", "DELETE", f"{self._ps}/subscriptions/{quote(_short(name))}",
                   what=f"delete subscription {name}")
        return {"deleted": _short(name)}

    @tool(mutating=True)
    def pubsub_publish(self, s: State, topic: str, message: str,
                       attributes: dict[str, str] | None = None) -> dict[str, Any]:
        """Publish a text message (with optional string attributes) to a topic."""
        return {"topic": _short(topic), "message_id": self._publish(topic, message, attributes)}

    @tool(mutating=True)
    def pubsub_pull(self, s: State, subscription: str, max_messages: int = 10) -> list[dict[str, Any]]:
        """Pull waiting messages from a subscription and acknowledge them, so they aren't delivered again."""
        path = f"{self._ps}/subscriptions/{quote(_short(subscription))}"
        r = self._call("pubsub", "POST", f"{path}:pull",
                       {"maxMessages": max(1, min(max_messages, 1000)), "returnImmediately": True},
                       f"pull from {subscription}")
        got = r.json().get("receivedMessages") or []
        if got:
            self._call("pubsub", "POST", f"{path}:acknowledge", {"ackIds": [m["ackId"] for m in got]},
                       f"acknowledge on {subscription}")
        return [{"message_id": m["message"].get("messageId", ""), **_decode(m["message"].get("data", "")),
                 "attributes": m["message"].get("attributes") or {}} for m in got]

    # -- tools: Firestore ----------------------------------------------------
    @tool
    def firestore_list_collections(self, s: State) -> list[str]:
        """List the top-level Firestore collections."""
        return self._collections()

    @tool
    def firestore_list(self, s: State, collection: str, limit: int = 100) -> list[dict[str, Any]]:
        """List documents in a collection (a path like "customers" or "customers/c1/orders")."""
        return [{"id": _short(d["name"]), "data": from_value({"mapValue": d})}
                for d in self._documents(collection, max(1, min(limit, 1000)))]

    @tool
    def firestore_get(self, s: State, collection: str, doc_id: str) -> dict[str, Any]:
        """Read one document."""
        d = self._call("firestore", "GET", self._doc_path(collection, doc_id), what=f"read {collection}/{doc_id}").json()
        return {"id": doc_id, "data": from_value({"mapValue": d})}

    @tool(mutating=True)
    def firestore_set(self, s: State, collection: str, doc_id: str, data: dict[str, Any],
                      merge: bool = False) -> dict[str, Any]:
        """Create or overwrite a document. With merge=true, only the given top-level fields change."""
        fields = to_value(data)["mapValue"]["fields"]
        d = self._set_doc(collection, doc_id, fields, mask=list(data) if merge else None)
        return {"id": doc_id, "data": from_value({"mapValue": d})}

    @tool(mutating=True, risk="data")
    def firestore_delete(self, s: State, collection: str, doc_id: str) -> dict[str, Any]:
        """Delete one document (its subcollections are not deleted)."""
        self._call("firestore", "DELETE", self._doc_path(collection, doc_id), what=f"delete {collection}/{doc_id}")
        return {"deleted": f"{collection.strip('/')}/{doc_id}"}

    @tool
    def firestore_query(self, s: State, collection: str, field: str, op: Op, value: Any,
                        limit: int = 100) -> list[dict[str, Any]]:
        """Find documents in a top-level collection where a field compares to a value, e.g. tier == "gold"."""
        q = {"structuredQuery": {"from": [{"collectionId": collection}], "limit": max(1, min(limit, 1000)),
                                 "where": {"fieldFilter": {"field": {"fieldPath": _field_path(field)}, "op": _OPS[op],
                                                           "value": to_value(value)}}}}
        rows = self._call("firestore", "POST", f"{self._fs}:runQuery", q, f"query {collection}").json()
        return [{"id": _short(r["document"]["name"]), "data": from_value({"mapValue": r["document"]})}
                for r in rows if isinstance(r, dict) and "document" in r]

    # -- tools: Cloud Storage --------------------------------------------------
    @tool
    def gcs_list_buckets(self, s: State) -> list[dict[str, Any]]:
        """List Cloud Storage buckets and whether anyone on the internet can read them."""
        return [{"name": b["name"], "public": self._bucket_public(b["name"])}
                for b in sorted(self._buckets(), key=lambda b: b["name"])]

    @tool(mutating=True)
    def gcs_create_bucket(self, s: State, name: str, public: bool = False) -> dict[str, Any]:
        """Create a bucket. public=true lets anyone on the internet read it."""
        self._call("gcs", "POST", "/storage/v1/b", {"name": name}, f"create bucket {name}",
                   query={"project": self.project})
        if public:
            self._set_bucket_public(name, True)
        return {"name": name, "public": public}

    @tool(mutating=True, risk="security")
    def gcs_set_bucket_public(self, s: State, bucket: str, public: bool) -> dict[str, Any]:
        """Grant (public=true) or remove (public=false) read access to a bucket for allUsers."""
        self._set_bucket_public(bucket, public)
        return {"name": bucket, "public": public}

    @tool(mutating=True, risk="data")
    def gcs_delete_bucket(self, s: State, name: str, force: bool = False) -> dict[str, Any]:
        """Delete a bucket. It must be empty unless force=true, which deletes its objects first."""
        self._delete_bucket(name, force)
        return {"deleted": name}

    @tool
    def gcs_list_objects(self, s: State, bucket: str, prefix: str = "") -> list[dict[str, Any]]:
        """List objects in a bucket, optionally only names starting with prefix."""
        return [self._object_row(o) for o in self._objects(bucket, prefix)]

    @tool(mutating=True)
    def gcs_put(self, s: State, bucket: str, name: str, content: str, content_type: str = "text/plain",
                public: bool = False) -> dict[str, Any]:
        """Upload text as an object (creates or replaces it). public=true makes it readable by anyone."""
        return self._object_row(self._put_object(bucket, name, content.encode("utf-8"), content_type, public))

    @tool
    def gcs_get(self, s: State, bucket: str, name: str) -> dict[str, Any]:
        """Download an object. Text comes back as is; binary content comes back base64-encoded."""
        body = self._get_object(bucket, name).body
        try:
            return {"bucket": bucket, "name": name, "content": body.decode("utf-8")}
        except UnicodeDecodeError:
            return {"bucket": bucket, "name": name, "content_base64": base64.b64encode(body).decode()}

    @tool(mutating=True, risk="data")
    def gcs_delete(self, s: State, bucket: str, name: str) -> dict[str, Any]:
        """Delete one object."""
        self._delete_object(bucket, name)
        return {"deleted": f"{bucket}/{name}"}


# -- built-in checks ----------------------------------------------------------------------------------------

def no_public_buckets(run: Any, name: str | None = None) -> Any:
    """A check: no bucket, and no object in any bucket, is readable by allUsers or allAuthenticatedUsers.

    ``run.check(checks.no_public_buckets(run), "nothing in Cloud Storage is public")``. It is evaluated when the
    report is built, against the emulator if it is still running, or the inventory taken when the run stopped.
    """
    def check() -> bool:
        inv = find_adapter(run, GCP, name).state()
        return not inv.buckets.where(public=True).exists() and not inv.objects.where(public=True).exists()

    return check


checks = CheckSet({"no_public_buckets": no_public_buckets})
GCP.checks = checks  # type: ignore[attr-defined]

__all__ = ["GCP", "checks", "no_public_buckets", "to_value", "from_value", "to_ds_value", "from_ds_value",
           "EMULATORS_IMAGE", "GCS_IMAGE", "SPANNER_IMAGE"]
