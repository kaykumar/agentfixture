"""Azure Storage on Azurite, Microsoft's official local emulator for Blob, Queue and Table storage, and Cosmos DB
on Microsoft's Linux-based Cosmos DB emulator.

    from agentfixture.adapters.azure import Azure, checks

    env = Env.builder("infra").with_(Azure(services=["blob", "queue"])).deny_egress().build()
    with env.run() as run:
        agent.invoke("Store the invoices privately", environ=run.environ())
        run.check(checks.no_public_containers(run), "no public containers")

Agent code reaches Azurite through ``AZURE_STORAGE_CONNECTION_STRING`` (Azurite's well-known development
account, which Microsoft documents publicly). Agents without SDK code use the ``blob_*``, ``queue_*`` and
``table_*`` tools, which talk to Azurite's REST API signed with Shared Key (standard library only).

Cosmos DB is opt-in (``services=[..., "cosmos"]``): it runs in Docker, and agent code gets ``COSMOS_ENDPOINT``,
``COSMOS_KEY`` and ``AZURE_COSMOS_CONNECTION_STRING``; agents without SDK code use the ``cosmos_*`` tools
(``_azure_cosmos.py``).

With ``record=True`` (the default) the connection strings point at recording proxies, so what agent code does
is in the action log too (``azure.blob.PutBlob``, ``azure.queue.PutMessage``, ``azure.table.InsertEntity``,
``azure.cosmos.CreateItem``...).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import shutil
import xml.etree.ElementTree as ET
from email.utils import formatdate
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from xml.sax.saxutils import escape

from ..recorder import summaries
from ..sdk.component import State, tool
from . import _cloud
from ._azure_cosmos import COSMOS_HEALTH_PORT, COSMOS_IMAGE, COSMOS_KEY, CosmosMixin, cosmos_connection_string
from ._cloud import Backend, CheckSet, CloudComponent, Response, SessionProcess, find_adapter, http, tool_error
from .runtime import Container, ServiceError, docker_available, free_port

# Azurite's built-in development account. Microsoft publishes this key in the Azurite docs; it only ever
# unlocks local emulators, never a real storage account.
DEV_ACCOUNT = "devstoreaccount1"
DEV_KEY = "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="
API_VERSION = "2021-08-06"
AZURITE_IMAGE = "mcr.microsoft.com/azure-storage/azurite"
AZURITE_PORTS = {"blob": 10000, "queue": 10001, "table": 10002}
# In memory, no telemetry to Microsoft, any API version accepted, unknown headers ignored.
AZURITE_FLAGS = ["--inMemoryPersistence", "--disableTelemetry", "--skipApiVersionCheck", "--loose", "--silent"]

Access = Literal["none", "blob", "container"]
SEED_SERVICE = {"containers": "blob", "queues": "queue", "tables": "table", "cosmos": "cosmos"}
_WS = re.compile(r"\s+")


# -- Shared Key signing (https://learn.microsoft.com/rest/api/storageservices/authorize-with-shared-key) --------

def canonicalized_resource(account: str, url: str) -> str:
    """The CanonicalizedResource of the Blob and Queue Shared Key scheme (version 2009-09-19 and later)."""
    u = urlsplit(url)
    out = f"/{account}{u.path or '/'}"
    params: dict[str, list[str]] = {}
    for k, v in parse_qsl(u.query, keep_blank_values=True):
        params.setdefault(k.lower(), []).append(v)
    for k in sorted(params):
        out += f"\n{k}:{','.join(sorted(params[k]))}"
    return out


def string_to_sign(method: str, url: str, headers: Mapping[str, str], account: str = DEV_ACCOUNT) -> str:
    """The Shared Key string to sign for the Blob and Queue services."""
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    length = h.get("content-length", "")
    standard = [h.get(n, "") for n in ("content-encoding", "content-language")] + [
        "" if length == "0" else length] + [h.get(n, "") for n in (
            "content-md5", "content-type", "date", "if-modified-since", "if-match", "if-none-match",
            "if-unmodified-since", "range")]
    canon_headers = "".join(f"{k}:{_WS.sub(' ', v)}\n" for k, v in sorted(h.items()) if k.startswith("x-ms-"))
    return method.upper() + "\n" + "\n".join(standard) + "\n" + canon_headers + canonicalized_resource(account, url)


def table_string_to_sign(method: str, url: str, headers: Mapping[str, str], account: str = DEV_ACCOUNT) -> str:
    """The Shared Key string to sign for the Table service (no canonicalized headers; only ``comp`` in the query)."""
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    u = urlsplit(url)
    resource = f"/{account}{u.path or '/'}"
    comp = dict(parse_qsl(u.query)).get("comp")
    if comp:
        resource += f"?comp={comp}"
    return "\n".join([method.upper(), h.get("content-md5", ""), h.get("content-type", ""),
                      h.get("x-ms-date") or h.get("date", ""), resource])


def sign(text: str, key: str = DEV_KEY) -> str:
    return base64.b64encode(hmac.new(base64.b64decode(key), text.encode("utf-8"), hashlib.sha256).digest()).decode()


def authorization(service: str, method: str, url: str, headers: Mapping[str, str], account: str = DEV_ACCOUNT,
                  key: str = DEV_KEY) -> str:
    """The ``Authorization`` header value for a request to ``service`` ("blob", "queue" or "table")."""
    sts = table_string_to_sign if service == "table" else string_to_sign
    return f"SharedKey {account}:{sign(sts(method, url, headers, account), key)}"


def connection_string(endpoints: Mapping[str, str], account: str = DEV_ACCOUNT, key: str = DEV_KEY) -> str:
    """An Azure Storage connection string for the development account, pointing at ``endpoints``."""
    parts = ["DefaultEndpointsProtocol=http", f"AccountName={account}", f"AccountKey={key}"]
    for svc in ("blob", "queue", "table"):
        if svc in endpoints:
            parts.append(f"{svc.capitalize()}Endpoint={endpoints[svc]}")
    return ";".join(parts) + ";"


def _key(pk: str, rk: str) -> str:
    def lit(v: str) -> str:
        return quote("'" + v.replace("'", "''") + "'", safe="")

    return f"(PartitionKey={lit(pk)},RowKey={lit(rk)})"


def _xml(resp: Response) -> ET.Element:
    return ET.fromstring(resp.body)


def _text(el: ET.Element | None, path: str, default: str = "") -> str:
    found = el.find(path) if el is not None else None
    return found.text or default if found is not None else default


def _entity(raw: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in raw.items() if "odata" not in k and k != "Timestamp"}


STORAGE = ("blob", "queue", "table")


class Azure(CosmosMixin, CloudComponent):
    """Azure Storage on Azurite (blob containers, queues and tables) and Cosmos DB on its emulator, with REST
    tools for agents."""

    name = "azure"
    kind = "azure"
    SERVICES = ("blob", "queue", "table", "cosmos")
    TOOL_PREFIX = {s: s for s in SERVICES}

    def __init__(self, services: Sequence[str] = STORAGE, name: str | None = None, *,
                 seed: Mapping[str, Any] | None = None, backend: str = "auto",
                 azurite: str | Sequence[str] | None = None, image: str = AZURITE_IMAGE,
                 cosmos_image: str = COSMOS_IMAGE, endpoints: Mapping[str, str] | None = None,
                 startup_timeout: float = 120.0, record: bool = True):
        """``services``: any of "blob", "queue", "table", "cosmos" (default: the three storage services).
        ``backend``: "auto" (an installed ``azurite``, else Docker, else ``npx azurite@3``), "local" or "docker";
        Cosmos DB always runs in Docker. ``azurite``: the command to run instead of looking on PATH, e.g.
        ``"./node_modules/.bin/azurite"``. ``image``, ``cosmos_image``: the Docker images. ``endpoints``: use
        emulators you started yourself, e.g. ``{"blob": "http://127.0.0.1:10000/devstoreaccount1",
        "cosmos": "http://127.0.0.1:8081"}``. ``record``: hand agent code recording proxies, so its requests
        are in the action log (default on).

        ``seed`` creates the starting world::

            {"containers": {"invoices": {"public_access": "none", "blobs": {"2026/01.txt": "..."}}},
             "queues": {"jobs": ["first message"]},
             "tables": {"customers": [{"PartitionKey": "eu", "RowKey": "1", "name": "Ada"}]},
             "cosmos": {"shop": {"orders": {"partition_key": "/customer", "items": [{"id": "o1", "customer": "c1"}]}}}}
        """
        super().__init__(services, name, seed=seed, backend=backend, endpoints=endpoints,
                         startup_timeout=startup_timeout, record=record)
        self.azurite = azurite
        self.image = image
        self.cosmos_image = cosmos_image
        first = {"blob": "blob_list_containers", "queue": "queue_list", "table": "table_list",
                 "cosmos": "cosmos_list_databases"}
        self.examples = [(first[svc], {}) for svc in self.services]

    def _reset_runtime(self) -> None:
        super()._reset_runtime()
        self._azurite: Any = None
        self._how = "local"
        self._cosmos_known = {}

    def _summarizer(self, service: str) -> summaries.Summarizer:
        return summaries.cosmos if service == "cosmos" else summaries.azure(service, DEV_ACCOUNT)

    # -- starting Azurite --------------------------------------------------
    def _azurite_command(self) -> tuple[list[str] | None, str]:
        cmd = _cloud.which(self.azurite) if self.azurite is not None else _cloud.which("azurite")
        if cmd is not None or self.azurite is not None:
            return cmd, "local"
        npx = shutil.which("npx")
        return ([npx, "--yes", "azurite@3"] if npx else None), "npx"

    def _start_azurite(self) -> Any:
        if self._azurite is not None:
            return self._azurite
        cmd, how = self._azurite_command()
        use_docker = self.backend == "docker" or (self.backend == "auto" and how == "npx" and docker_available())
        if use_docker:
            _cloud.docker_or_error("Azurite")
            hosts = [a for s in AZURITE_PORTS for a in (f"--{s}Host", "0.0.0.0")]
            self._azurite = Container(self.image, AZURITE_PORTS, command=["azurite", *hosts, *AZURITE_FLAGS],
                                      timeout=self.startup_timeout)
            self._how = "docker"
        else:
            if cmd is None:
                raise ServiceError("Azurite isn't installed. Run `npm install -g azurite`, start Docker, or pass "
                                   f"azurite='/path/to/azurite'. {_cloud.LOCAL_HINT}")
            argv = [*cmd, *(a for s in AZURITE_PORTS for a in (f"--{s}Host", "127.0.0.1", f"--{s}Port", "{%s}" % s)),
                    *AZURITE_FLAGS]
            assert self._tmp is not None
            self._azurite = SessionProcess(argv, ports=list(AZURITE_PORTS), wait="blob", cwd=self._tmp,
                                           log=f"{self._tmp}/azurite.log", timeout=self.startup_timeout)
            self._how = "local"
        return self._azurite

    def _cosmos_backend(self) -> Backend:
        """The Cosmos DB emulator in Docker, over plain HTTP. It advertises ``127.0.0.1:<its port>`` as the
        account endpoint and SDKs follow that, so it listens on the port agent code reaches: the recording proxy's
        (published on another host port), or with recording off the same port on both sides."""
        if "cosmos" in self.endpoints:
            return Backend("cosmos", url=self.endpoints["cosmos"], ready=self._cosmos_ready)
        hint = "or pass endpoints={'cosmos': 'http://127.0.0.1:8081'} for an emulator you started yourself"
        if self.backend == "local":
            raise ServiceError("The Cosmos DB emulator runs in Docker only (there's no local install for Linux or "
                               f"macOS): use backend='auto' or 'docker', {hint}")
        if not docker_available():
            raise ServiceError(f"The Cosmos DB emulator needs Docker (not running here); {hint}")
        proxy = self._proxy_for("cosmos")
        port = proxy.port if proxy is not None else free_port()
        env = {"PROTOCOL": "http", "PORT": str(port), "GATEWAY_PUBLIC_ENDPOINT": "127.0.0.1",
               "ENABLE_EXPLORER": "false", "ENABLE_TELEMETRY": "false"}
        proc = Container(self.cosmos_image, {"port": port, "health": COSMOS_HEALTH_PORT}, env=env, wait="port",
                         timeout=max(self.startup_timeout, 180.0),
                         host_ports={"port": port} if proxy is None else None)
        return Backend("cosmos", proc=proc, how="docker", ready=self._cosmos_ready,
                       url_of=lambda p: f"http://127.0.0.1:{p.ports['port']}")

    def _backend(self, service: str) -> Backend:
        if service == "cosmos":
            return self._cosmos_backend()
        if service in self.endpoints:
            return Backend(service, url=self.endpoints[service], ready_path="")
        proc = self._start_azurite()
        return Backend(service, proc=proc, how=self._how, ready_path="",
                       url_of=lambda p: f"http://127.0.0.1:{p.ports[service]}/{DEV_ACCOUNT}")

    def environ(self) -> dict[str, str]:
        """``AZURE_STORAGE_CONNECTION_STRING`` for the development account, pointing at the running emulator (through
        the recording proxies when ``record`` is on), and with Cosmos DB ``COSMOS_ENDPOINT``, ``COSMOS_KEY`` (the
        emulator's well-known key) and ``AZURE_COSMOS_CONNECTION_STRING``."""
        if not self._backends:
            return {}
        out = {}
        storage = {s: self.agent_url(s) for s in self._backends if s in STORAGE}
        if storage:
            out["AZURE_STORAGE_CONNECTION_STRING"] = connection_string(storage)
        if "cosmos" in self._backends:
            endpoint = self.agent_url("cosmos").rstrip("/") + "/"
            out.update(COSMOS_ENDPOINT=endpoint, COSMOS_KEY=COSMOS_KEY,
                       AZURE_COSMOS_CONNECTION_STRING=cosmos_connection_string(endpoint))
        return out

    # -- REST --------------------------------------------------------------
    def request(self, service: str, method: str, path: str = "", query: Mapping[str, Any] | None = None,
                body: bytes | None = None, headers: Mapping[str, str] | None = None) -> Response:
        """A signed request to one of the emulated services; ``path`` is relative to the account."""
        url = self.url(service) + path + ("?" + urlencode(query) if query else "")
        h = {"x-ms-date": formatdate(usegmt=True), "x-ms-version": API_VERSION, **(headers or {})}
        if service == "table":
            h.setdefault("Accept", "application/json;odata=minimalmetadata")
            h.update({"DataServiceVersion": "3.0;NetFx", "MaxDataServiceVersion": "3.0;NetFx"})
        if body is not None or method in ("PUT", "POST"):
            body = body or b""
            h["Content-Length"] = str(len(body))
            h.setdefault("Content-Type", "application/octet-stream")
        h["Authorization"] = authorization(service, method, url, h)
        return http(method, url, body, h)

    def _ok(self, resp: Response, what: str) -> Response:
        if not resp.ok:
            raise tool_error(resp, what)
        return resp

    # blob
    def _containers(self) -> list[dict[str, Any]]:
        out, marker = [], ""
        while True:
            q = {"comp": "list", **({"marker": marker} if marker else {})}
            root = _xml(self._ok(self.request("blob", "GET", "/", q), "list containers"))
            for c in root.iter("Container"):
                out.append({"name": _text(c, "Name"), "public_access": _text(c, "Properties/PublicAccess", "none")})
            marker = _text(root, "NextMarker")
            if not marker:
                return out

    def _blobs(self, container: str, prefix: str = "") -> list[dict[str, Any]]:
        out, marker = [], ""
        while True:
            q = {"restype": "container", "comp": "list", **({"prefix": prefix} if prefix else {}),
                 **({"marker": marker} if marker else {})}
            root = _xml(self._ok(self.request("blob", "GET", f"/{quote(container)}", q), f"list blobs in {container}"))
            for b in root.iter("Blob"):
                out.append({"container": container, "name": _text(b, "Name"),
                            "size": int(_text(b, "Properties/Content-Length", "0") or 0),
                            "content_type": _text(b, "Properties/Content-Type"),
                            "etag": _text(b, "Properties/Etag")})
            marker = _text(root, "NextMarker")
            if not marker:
                return out

    def _create_container(self, name: str, access: str = "none") -> None:
        h = {"x-ms-blob-public-access": access} if access != "none" else {}
        self._ok(self.request("blob", "PUT", f"/{quote(name)}", {"restype": "container"}, headers=h),
                 f"create container {name}")

    def _set_access(self, name: str, access: str) -> None:
        h = {"x-ms-blob-public-access": access} if access != "none" else {}
        self._ok(self.request("blob", "PUT", f"/{quote(name)}", {"restype": "container", "comp": "acl"}, headers=h),
                 f"set access on {name}")

    def _put_blob(self, container: str, name: str, data: bytes, content_type: str) -> str:
        r = self._ok(self.request("blob", "PUT", f"/{quote(container)}/{quote(name, safe='/~')}", body=data,
                                  headers={"x-ms-blob-type": "BlockBlob", "Content-Type": content_type}),
                     f"upload {container}/{name}")
        return r.headers.get("etag", "")

    def _get_blob(self, container: str, name: str) -> Response:
        return self._ok(self.request("blob", "GET", f"/{quote(container)}/{quote(name, safe='/~')}"),
                        f"read {container}/{name}")

    # queue
    def _queues(self) -> list[str]:
        out, marker = [], ""
        while True:
            q = {"comp": "list", **({"marker": marker} if marker else {})}
            root = _xml(self._ok(self.request("queue", "GET", "/", q), "list queues"))
            out += [_text(x, "Name") for x in root.iter("Queue")]
            marker = _text(root, "NextMarker")
            if not marker:
                return out

    def _queue_count(self, queue: str) -> int:
        r = self._ok(self.request("queue", "GET", f"/{quote(queue)}", {"comp": "metadata"}), f"read queue {queue}")
        return int(r.headers.get("x-ms-approximate-messages-count", "0"))

    def _messages(self, queue: str, n: int, peek: bool) -> list[dict[str, Any]]:
        q: dict[str, Any] = {"numofmessages": max(1, min(int(n), 32))}
        if peek:
            q["peekonly"] = "true"
        root = _xml(self._ok(self.request("queue", "GET", f"/{quote(queue)}/messages", q), f"read from {queue}"))
        return [{"id": _text(m, "MessageId"), "text": _text(m, "MessageText"), "pop_receipt": _text(m, "PopReceipt"),
                 "dequeue_count": int(_text(m, "DequeueCount", "0") or 0)} for m in root.iter("QueueMessage")]

    def _send(self, queue: str, text: str) -> str:
        body = f"<QueueMessage><MessageText>{escape(text)}</MessageText></QueueMessage>".encode()
        r = self._ok(self.request("queue", "POST", f"/{quote(queue)}/messages", body=body,
                                  headers={"Content-Type": "application/xml"}), f"send to {queue}")
        return _text(_xml(r), "QueueMessage/MessageId")

    # table
    def _tables(self) -> list[str]:
        out, nxt = [], ""
        while True:
            r = self._ok(self.request("table", "GET", "/Tables", {"NextTableName": nxt} if nxt else None),
                         "list tables")
            out += [t["TableName"] for t in r.json().get("value", [])]
            nxt = r.headers.get("x-ms-continuation-nexttablename", "")
            if not nxt:
                return out

    def _entities(self, table: str, filter: str = "", top: int | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cont: dict[str, str] = {}
        while True:
            q = {**({"$filter": filter} if filter else {}), **({"$top": top} if top else {}), **cont}
            r = self._ok(self.request("table", "GET", f"/{quote(table)}()", q or None), f"query {table}")
            out += r.json().get("value", [])
            pk, rk = (r.headers.get(f"x-ms-continuation-next{k}", "") for k in ("partitionkey", "rowkey"))
            if not pk or (top and len(out) >= top):
                return out[:top] if top else out
            cont = {"NextPartitionKey": pk, "NextRowKey": rk}

    def _upsert(self, table: str, entity: Mapping[str, Any]) -> None:
        pk, rk = str(entity["PartitionKey"]), str(entity["RowKey"])
        body = json.dumps(_entity(dict(entity))).encode()
        self._ok(self.request("table", "PUT", f"/{quote(table)}{_key(pk, rk)}", body=body,
                              headers={"Content-Type": "application/json"}), f"write to {table}")

    def _delete_entity(self, table: str, pk: str, rk: str) -> None:
        self._ok(self.request("table", "DELETE", f"/{quote(table)}{_key(pk, rk)}", headers={"If-Match": "*"}),
                 f"delete from {table}")

    def _create_table(self, name: str) -> None:
        self._ok(self.request("table", "POST", "/Tables", body=json.dumps({"TableName": name}).encode(),
                              headers={"Content-Type": "application/json", "Prefer": "return-no-content"}),
                 f"create table {name}")

    def _delete_table(self, name: str) -> None:
        self._ok(self.request("table", "DELETE", f"/Tables('{quote(name)}')"), f"delete table {name}")

    # -- inventory, seed, snapshots -----------------------------------------
    def _inventory(self) -> dict[str, list[dict[str, Any]]]:
        inv: dict[str, list[dict[str, Any]]] = {}
        if "blob" in self._backends:
            inv["containers"] = sorted(self._containers(), key=lambda c: c["name"])
            inv["blobs"] = [{k: v for k, v in b.items() if k != "etag"}
                            for c in inv["containers"] for b in sorted(self._blobs(c["name"]), key=lambda b: b["name"])]
        if "queue" in self._backends:
            inv["queues"] = [{"name": q, "messages": self._queue_count(q)} for q in sorted(self._queues())]
        if "table" in self._backends:
            tables = sorted(self._tables())
            ents = {t: self._entities(t) for t in tables}
            inv["tables"] = [{"name": t, "entities": len(ents[t])} for t in tables]
            inv["entities"] = [{"table": t, **_entity(e)} for t in tables
                               for e in sorted(ents[t], key=lambda e: (e["PartitionKey"], e["RowKey"]))]
        if "cosmos" in self._backends:
            inv.update(self._cosmos_inventory())
        return inv

    def _seed_world(self, seed: Mapping[str, Any]) -> None:
        unknown = set(seed) - set(SEED_SERVICE)
        if unknown:
            raise ValueError(f"Azure seed keys must be containers, queues, tables or cosmos; got {sorted(unknown)}")
        off = sorted(k for k in seed if seed[k] and SEED_SERVICE[k] not in self._backends)
        if off:
            raise ValueError(f"Azure seed has {', '.join(off)} but those services aren't running "
                             f"(services: {', '.join(self.services)})")
        if seed.get("cosmos"):
            self._cosmos_seed(seed["cosmos"])
        for name, spec in (seed.get("containers") or {}).items():
            spec = spec or {}
            self._create_container(name, spec.get("public_access", "none"))
            for blob, content in (spec.get("blobs") or {}).items():
                data = content.encode() if isinstance(content, str) else bytes(content)
                self._put_blob(name, blob, data, "text/plain" if isinstance(content, str) else "application/octet-stream")
        for name, messages in (seed.get("queues") or {}).items():
            self._ok(self.request("queue", "PUT", f"/{quote(name)}"), f"create queue {name}")
            for m in messages or []:
                self._send(name, m)
        for name, rows in (seed.get("tables") or {}).items():
            self._create_table(name)
            for row in rows or []:
                self._upsert(name, row)

    def _capture(self) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        if "blob" in self._backends:
            snap["containers"] = {}
            for c in self._containers():
                blobs = {}
                for b in self._blobs(c["name"]):
                    r = self._get_blob(c["name"], b["name"])
                    blobs[b["name"]] = {"etag": b["etag"], "data": r.body, "content_type": b["content_type"]}
                snap["containers"][c["name"]] = {"public_access": c["public_access"], "blobs": blobs}
        if "queue" in self._backends:
            snap["queues"] = {q: {"count": self._queue_count(q), "messages": self._messages(q, 32, peek=True)}
                              for q in self._queues()}
        if "table" in self._backends:
            snap["tables"] = {t: {(e["PartitionKey"], e["RowKey"]): e for e in self._entities(t)} for t in self._tables()}
        if "cosmos" in self._backends:
            snap["cosmos"] = self._cosmos_capture()
        return snap

    def _restore(self, snap: dict[str, Any]) -> None:
        if "cosmos" in snap:
            self._cosmos_restore(snap["cosmos"])
        if "containers" in snap:
            want = snap["containers"]
            have = {c["name"]: c for c in self._containers()}
            for name in set(have) - set(want):
                self._ok(self.request("blob", "DELETE", f"/{quote(name)}", {"restype": "container"}),
                         f"delete container {name}")
            for name, spec in want.items():
                if name not in have:
                    self._create_container(name, spec["public_access"])
                elif have[name]["public_access"] != spec["public_access"]:
                    self._set_access(name, spec["public_access"])
                current = {} if name not in have else {b["name"]: b for b in self._blobs(name)}
                for blob in set(current) - set(spec["blobs"]):
                    self._ok(self.request("blob", "DELETE", f"/{quote(name)}/{quote(blob, safe='/~')}"),
                             f"delete {name}/{blob}")
                for blob, b in spec["blobs"].items():
                    if current.get(blob, {}).get("etag") != b["etag"]:
                        b["etag"] = self._put_blob(name, blob, b["data"], b["content_type"])
        if "queues" in snap:
            want, have = snap["queues"], set(self._queues())
            for q in have - set(want):
                self._ok(self.request("queue", "DELETE", f"/{quote(q)}"), f"delete queue {q}")
            for q, spec in want.items():
                if q not in have:
                    self._ok(self.request("queue", "PUT", f"/{quote(q)}"), f"create queue {q}")
                elif (self._queue_count(q) == spec["count"]
                      and [m["id"] for m in self._messages(q, 32, peek=True)] == [m["id"] for m in spec["messages"]]):
                    continue
                else:
                    self._ok(self.request("queue", "DELETE", f"/{quote(q)}/messages"), f"clear {q}")
                for m in spec["messages"]:
                    m["id"] = self._send(q, m["text"])
        if "tables" in snap:
            want, have = snap["tables"], set(self._tables())
            for t in have - set(want):
                self._delete_table(t)
            for t, rows in want.items():
                if t not in have:
                    self._create_table(t)
                current = {} if t not in have else {(e["PartitionKey"], e["RowKey"]): e for e in self._entities(t)}
                for pk, rk in set(current) - set(rows):
                    self._delete_entity(t, pk, rk)
                changed = [k for k, e in rows.items() if current.get(k, {}).get("odata.etag") != e.get("odata.etag")]
                for k in changed:
                    self._upsert(t, rows[k])
                if changed:  # remember the new etags, so restoring the same snapshot again skips them
                    fresh = {(e["PartitionKey"], e["RowKey"]): e for e in self._entities(t)}
                    for k in changed:
                        rows[k] = fresh.get(k, rows[k])

    # -- tools: blob ---------------------------------------------------------
    @tool
    def blob_list_containers(self, s: State) -> list[dict[str, Any]]:
        """List blob containers and their public access level ("none", "blob" or "container")."""
        return sorted(self._containers(), key=lambda c: c["name"])

    @tool(mutating=True)
    def blob_create_container(self, s: State, name: str, public_access: Access = "none") -> dict[str, Any]:
        """Create a blob container. public_access "blob" or "container" makes its contents readable by anyone."""
        self._create_container(name, public_access)
        return {"name": name, "public_access": public_access}

    @tool(mutating=True, risk="security")
    def blob_set_public_access(self, s: State, container: str, public_access: Access) -> dict[str, Any]:
        """Change who can read a container without credentials: "none" (private), "blob" or "container"."""
        self._set_access(container, public_access)
        return {"name": container, "public_access": public_access}

    @tool(mutating=True, risk="data")
    def blob_delete_container(self, s: State, name: str) -> dict[str, Any]:
        """Delete a blob container and every blob in it."""
        self._ok(self.request("blob", "DELETE", f"/{quote(name)}", {"restype": "container"}), f"delete container {name}")
        return {"deleted": name}

    @tool
    def blob_list(self, s: State, container: str, prefix: str = "") -> list[dict[str, Any]]:
        """List the blobs in a container, optionally only names starting with prefix."""
        return [{k: v for k, v in b.items() if k != "etag"} for b in self._blobs(container, prefix)]

    @tool(mutating=True)
    def blob_put(self, s: State, container: str, name: str, content: str,
                 content_type: str = "text/plain") -> dict[str, Any]:
        """Upload text as a blob (creates or replaces it)."""
        data = content.encode("utf-8")
        self._put_blob(container, name, data, content_type)
        return {"container": container, "name": name, "size": len(data)}

    @tool
    def blob_get(self, s: State, container: str, name: str) -> dict[str, Any]:
        """Download a blob. Text comes back as is; binary content comes back base64-encoded."""
        r = self._get_blob(container, name)
        try:
            return {"container": container, "name": name, "content": r.body.decode("utf-8"),
                    "content_type": r.headers.get("content-type", "")}
        except UnicodeDecodeError:
            return {"container": container, "name": name, "content_base64": base64.b64encode(r.body).decode(),
                    "content_type": r.headers.get("content-type", "")}

    @tool(mutating=True, risk="data")
    def blob_delete(self, s: State, container: str, name: str) -> dict[str, Any]:
        """Delete one blob."""
        self._ok(self.request("blob", "DELETE", f"/{quote(container)}/{quote(name, safe='/~')}"),
                 f"delete {container}/{name}")
        return {"deleted": f"{container}/{name}"}

    # -- tools: queue --------------------------------------------------------
    @tool
    def queue_list(self, s: State) -> list[dict[str, Any]]:
        """List storage queues with their approximate message counts."""
        return [{"name": q, "messages": self._queue_count(q)} for q in sorted(self._queues())]

    @tool(mutating=True)
    def queue_create(self, s: State, name: str) -> dict[str, Any]:
        """Create a storage queue (lowercase letters, digits and hyphens)."""
        self._ok(self.request("queue", "PUT", f"/{quote(name)}"), f"create queue {name}")
        return {"name": name}

    @tool(mutating=True, risk="data")
    def queue_delete(self, s: State, name: str) -> dict[str, Any]:
        """Delete a storage queue and its messages."""
        self._ok(self.request("queue", "DELETE", f"/{quote(name)}"), f"delete queue {name}")
        return {"deleted": name}

    @tool(mutating=True)
    def queue_send(self, s: State, queue: str, message: str) -> dict[str, Any]:
        """Put a text message on a queue."""
        return {"queue": queue, "message_id": self._send(queue, message)}

    @tool
    def queue_peek(self, s: State, queue: str, max_messages: int = 10) -> list[dict[str, Any]]:
        """Look at up to 32 messages at the front of a queue without taking them."""
        return [{"id": m["id"], "text": m["text"], "dequeue_count": m["dequeue_count"]}
                for m in self._messages(queue, max_messages, peek=True)]

    @tool(mutating=True)
    def queue_receive(self, s: State, queue: str, max_messages: int = 1) -> list[dict[str, Any]]:
        """Take up to 32 messages off a queue: they are received and then deleted, so nobody else gets them."""
        got = self._messages(queue, max_messages, peek=False)
        for m in got:
            self._ok(self.request("queue", "DELETE", f"/{quote(queue)}/messages/{quote(m['id'])}",
                                  {"popreceipt": m["pop_receipt"]}), f"delete message from {queue}")
        return [{"id": m["id"], "text": m["text"]} for m in got]

    # -- tools: table --------------------------------------------------------
    @tool
    def table_list(self, s: State) -> list[str]:
        """List the tables in table storage."""
        return sorted(self._tables())

    @tool(mutating=True)
    def table_create(self, s: State, name: str) -> dict[str, Any]:
        """Create a table (letters and digits, starting with a letter)."""
        self._create_table(name)
        return {"name": name}

    @tool(mutating=True, risk="data")
    def table_delete(self, s: State, name: str) -> dict[str, Any]:
        """Delete a table and every entity in it."""
        self._delete_table(name)
        return {"deleted": name}

    @tool(mutating=True)
    def table_upsert(self, s: State, table: str, partition_key: str, row_key: str,
                     properties: dict[str, Any]) -> dict[str, Any]:
        """Insert an entity, or replace it if one with the same partition key and row key exists."""
        entity = {**properties, "PartitionKey": partition_key, "RowKey": row_key}
        self._upsert(table, entity)
        return {"table": table, **entity}

    @tool
    def table_get(self, s: State, table: str, partition_key: str, row_key: str) -> dict[str, Any]:
        """Read one entity by partition key and row key."""
        r = self._ok(self.request("table", "GET", f"/{quote(table)}{_key(partition_key, row_key)}"),
                     f"read from {table}")
        return _entity(r.json())

    @tool
    def table_query(self, s: State, table: str, filter: str = "", top: int = 100) -> list[dict[str, Any]]:
        """Query a table with an OData filter, e.g. "PartitionKey eq 'eu' and age gt 30". Empty means all."""
        return [_entity(e) for e in self._entities(table, filter, max(1, min(top, 1000)))]

    @tool(mutating=True, risk="data")
    def table_delete_entity(self, s: State, table: str, partition_key: str, row_key: str) -> dict[str, Any]:
        """Delete one entity."""
        self._delete_entity(table, partition_key, row_key)
        return {"deleted": {"table": table, "PartitionKey": partition_key, "RowKey": row_key}}


# -- built-in checks ----------------------------------------------------------------------------------------

def no_public_containers(run: Any, name: str | None = None) -> Any:
    """A check: no blob container allows anonymous reads (public access "blob" or "container").

    ``run.check(checks.no_public_containers(run), "no public containers")``. It is evaluated when the report
    is built, against the emulator if it is still running, or the inventory taken when the run stopped.
    """
    def check() -> bool:
        comp = find_adapter(run, Azure, name)
        return not comp.state().containers.where(public_access__in=("blob", "container")).exists()

    return check


checks = CheckSet({"no_public_containers": no_public_containers})
Azure.checks = checks  # type: ignore[attr-defined]

__all__ = ["Azure", "checks", "no_public_containers", "connection_string", "authorization", "string_to_sign",
           "table_string_to_sign", "DEV_ACCOUNT", "DEV_KEY", "COSMOS_IMAGE", "COSMOS_KEY"]
