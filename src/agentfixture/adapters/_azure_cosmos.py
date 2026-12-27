"""Cosmos DB (API for NoSQL) for the Azure adapter, on Microsoft's Linux-based emulator (vNext).

A mixin of ``Azure`` (see ``azure.py``): master-key signing, the REST calls, the inventory, snapshots and the
``cosmos_*`` tools, standard library only. The emulator runs in Docker with ``PROTOCOL=http``, so the recording
proxy can read what agent code sends, and it is told to advertise the proxy's address as its endpoint: the
SDKs read the account's endpoint from ``GET /`` and send everything after that there.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from email.utils import formatdate
from typing import TYPE_CHECKING, Any, Mapping
from urllib.parse import quote

from ..sdk.component import State, ToolError, tool
from ._cloud import Response, http, tool_error
from .runtime import ServiceError

# The emulator's well-known account key. Microsoft publishes it in the emulator docs; it only ever unlocks a
# local emulator (and the vNext emulator doesn't check it).
COSMOS_KEY = "C2y6yDjf5/R+ob0N8A7Cgv30VRDJIWEHLM+4QDU5DE2nQ9nDuVTqobD4b8mGGyPMbIZnqyMsEcaGQy67XIw/Jw=="
COSMOS_VERSION = "2018-12-31"
# A dated vNext build rather than vnext-latest, so a run today and next month start the same emulator.
COSMOS_IMAGE = "mcr.microsoft.com/cosmosdb/linux/azure-cosmos-emulator:vnext-EN20261123"
COSMOS_HEALTH_PORT = 8080
_SYSTEM = ("_rid", "_self", "_etag", "_attachments", "_ts", "_lsn")


def cosmos_resource(path: str) -> tuple[str, str]:
    """(resource type, resource link) of a request path, as the master-key signature wants them: a feed
    (``dbs/d/colls``) is signed with its parent's link, a resource (``dbs/d``) with its own."""
    segs = [s for s in path.strip("/").split("/") if s]
    if not segs:
        return "", ""
    if len(segs) % 2:
        return segs[-1], "/".join(segs[:-1])
    return segs[-2], "/".join(segs)


def cosmos_authorization(verb: str, resource_type: str, resource_link: str, date: str, key: str = COSMOS_KEY) -> str:
    """The ``Authorization`` header for Cosmos DB's master key scheme (already URL-encoded)."""
    text = f"{verb.lower()}\n{resource_type.lower()}\n{resource_link}\n{date.lower()}\n\n"
    sig = base64.b64encode(hmac.new(base64.b64decode(key), text.encode("utf-8"), hashlib.sha256).digest()).decode()
    return quote(f"type=master&ver=1.0&sig={sig}", safe="")


def cosmos_connection_string(endpoint: str, key: str = COSMOS_KEY) -> str:
    return f"AccountEndpoint={endpoint.rstrip('/')}/;AccountKey={key};"


def _clean(item: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in _SYSTEM}


def _pk_value(item: Mapping[str, Any], path: str) -> Any:
    """The value at a partition key path like ``/customer/id``; ``{}`` (undefined) when missing."""
    cur: Any = item
    for part in [p for p in path.split("/") if p]:
        if not isinstance(cur, Mapping) or part not in cur:
            return {}
        cur = cur[part]
    return cur


def _seg(name: str, what: str) -> str:
    if not name or any(c in name for c in "/\\?#"):
        raise ToolError("invalid_arguments", f"{what} {name!r} can't be empty or contain / \\ ? #")
    return name


class CosmosMixin:
    """The Cosmos DB part of ``Azure``."""

    if TYPE_CHECKING:
        _backends: dict[str, Any]

        def url(self, service: str) -> str: ...

    _cosmos_known: dict[str, dict[str, str]]  # databases and containers this run created: a fallback for listing

    # -- REST --------------------------------------------------------------
    def cosmos_request(self, method: str, path: str, body: Any = None, headers: Mapping[str, str] | None = None,
                       raw: bytes | None = None) -> Response:
        """A signed request to the emulator; ``path`` is like ``dbs/shop/colls/orders/docs``."""
        rtype, link = cosmos_resource(path)
        date = formatdate(usegmt=True)
        h = {"x-ms-date": date, "x-ms-version": COSMOS_VERSION, "Accept": "application/json",
             "Authorization": cosmos_authorization(method, rtype, link, date), **(headers or {})}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        url = self.url("cosmos") + "/" + "/".join(quote(s, safe="") for s in path.strip("/").split("/") if s)
        return http(method, url, data, h)

    def _cosmos_ok(self, r: Response, what: str) -> Response:
        if not r.ok:
            raise tool_error(r, what)
        return r

    def _cosmos_pages(self, method: str, path: str, key: str, body: Any = None,
                      headers: Mapping[str, str] | None = None) -> list[dict[str, Any]] | None:
        """Every page of a feed or query (``x-ms-continuation``); None if the emulator refuses it."""
        out: list[dict[str, Any]] = []
        cont = ""
        while True:
            h = {"x-ms-max-item-count": "1000", **(headers or {}), **({"x-ms-continuation": cont} if cont else {})}
            r = self.cosmos_request(method, path, body, h)
            if not r.ok:
                return None
            out += r.json().get(key) or []
            cont = r.headers.get("x-ms-continuation", "")
            if not cont:
                return out

    def _cosmos_query_headers(self) -> dict[str, str]:
        return {"Content-Type": "application/query+json", "x-ms-documentdb-isquery": "True",
                "x-ms-documentdb-query-enablecrosspartition": "True"}

    def _cosmos_list(self, path: str, key: str) -> list[dict[str, Any]] | None:
        """A list of databases or containers: the feed, or a query on it (an emulator that doesn't serve one)."""
        got = self._cosmos_pages("GET", path, key)
        if got is None:
            got = self._cosmos_pages("POST", path, key, {"query": "SELECT * FROM root", "parameters": []},
                                     self._cosmos_query_headers())
        return got

    def _cosmos_databases(self) -> list[str]:
        got = self._cosmos_list("dbs", "Databases")
        return sorted(d["id"] for d in got) if got is not None else sorted(self._cosmos_known)

    def _cosmos_containers(self, db: str) -> dict[str, str]:
        """Container name -> partition key path."""
        got = self._cosmos_list(f"dbs/{_seg(db, 'database')}/colls", "DocumentCollections")
        if got is None:
            self._cosmos_ok(self.cosmos_request("GET", f"dbs/{db}"), f"read database {db}")  # missing, or no feed?
            got = []
            for name in self._cosmos_known.get(db, {}):
                r = self.cosmos_request("GET", f"dbs/{db}/colls/{name}")
                if r.ok:
                    got.append(r.json())
        return {c["id"]: ",".join((c.get("partitionKey") or {}).get("paths") or ["/id"]) for c in got}

    def _cosmos_items(self, db: str, container: str) -> list[dict[str, Any]]:
        path = f"dbs/{_seg(db, 'database')}/colls/{_seg(container, 'container')}/docs"
        got = self._cosmos_pages("POST", path, "Documents", {"query": "SELECT * FROM c", "parameters": []},
                                 self._cosmos_query_headers())
        if got is None:
            got = self._cosmos_pages("GET", path, "Documents", headers={
                "x-ms-documentdb-query-enablecrosspartition": "True"})
        if got is None:
            raise tool_error(self.cosmos_request("GET", path), f"list items in {db}/{container}")
        return got

    def _cosmos_create_db(self, name: str) -> None:
        self._cosmos_ok(self.cosmos_request("POST", "dbs", {"id": _seg(name, "database")}), f"create database {name}")
        self._cosmos_known.setdefault(name, {})

    def _cosmos_delete_db(self, name: str) -> None:
        self._cosmos_ok(self.cosmos_request("DELETE", f"dbs/{_seg(name, 'database')}"), f"delete database {name}")
        self._cosmos_known.pop(name, None)

    def _cosmos_create_container(self, db: str, name: str, partition_key: str) -> None:
        paths = [p.strip() for p in partition_key.split(",") if p.strip()] or ["/id"]
        if any(not p.startswith("/") for p in paths):
            raise ToolError("invalid_arguments", f"partition_key {partition_key!r} must be a path like /customer")
        spec = {"id": _seg(name, "container"),
                "partitionKey": {"paths": paths, "kind": "MultiHash" if len(paths) > 1 else "Hash", "version": 2}}
        self._cosmos_ok(self.cosmos_request("POST", f"dbs/{_seg(db, 'database')}/colls", spec),
                        f"create container {db}/{name}")
        self._cosmos_known.setdefault(db, {})[name] = ",".join(paths)

    def _cosmos_delete_container(self, db: str, name: str) -> None:
        self._cosmos_ok(self.cosmos_request("DELETE", f"dbs/{_seg(db, 'database')}/colls/{_seg(name, 'container')}"),
                        f"delete container {db}/{name}")
        self._cosmos_known.get(db, {}).pop(name, None)

    def _cosmos_pk_header(self, pk_path: str, item: Mapping[str, Any] | None = None, value: Any = None) -> str:
        paths = pk_path.split(",")
        if item is not None:
            values = [_pk_value(item, p) for p in paths]
        else:
            values = list(value) if len(paths) > 1 and isinstance(value, (list, tuple)) else [value]
        return json.dumps(values)

    def _cosmos_pk_path(self, db: str, container: str) -> str:
        r = self._cosmos_ok(self.cosmos_request("GET", f"dbs/{_seg(db, 'database')}/colls/{_seg(container, 'container')}"),
                            f"read container {db}/{container}")
        return ",".join((r.json().get("partitionKey") or {}).get("paths") or ["/id"])

    def _cosmos_upsert(self, db: str, container: str, item: Mapping[str, Any], pk_path: str) -> dict[str, Any]:
        if not isinstance(item.get("id"), str) or not item["id"]:
            raise ToolError("invalid_arguments", "an item needs a string \"id\"")
        h = {"x-ms-documentdb-is-upsert": "True",
             "x-ms-documentdb-partitionkey": self._cosmos_pk_header(pk_path, item)}
        r = self.cosmos_request("POST", f"dbs/{db}/colls/{container}/docs", _clean(item), h)
        return self._cosmos_ok(r, f"write to {db}/{container}").json()

    def _cosmos_delete_item(self, db: str, container: str, item_id: str, pk_header: str) -> None:
        r = self.cosmos_request("DELETE", f"dbs/{db}/colls/{container}/docs/{_seg(item_id, 'id')}",
                                headers={"x-ms-documentdb-partitionkey": pk_header})
        self._cosmos_ok(r, f"delete {item_id} from {db}/{container}")

    def _cosmos_find(self, db: str, container: str, item_id: str, partition_key: Any) -> tuple[dict[str, Any], str]:
        """An item and its partition key header; without a partition key it's looked up by id."""
        pk_path = self._cosmos_pk_path(db, container)
        if partition_key is None and pk_path != "/id":
            hits = [i for i in self._cosmos_items(db, container) if i.get("id") == item_id]
            if not hits:
                raise ToolError("not_found", f"No item {item_id!r} in {db}/{container}", status=404)
            return hits[0], self._cosmos_pk_header(pk_path, hits[0])
        header = self._cosmos_pk_header(pk_path, value=item_id if partition_key is None else partition_key)
        r = self.cosmos_request("GET", f"dbs/{db}/colls/{container}/docs/{_seg(item_id, 'id')}",
                                headers={"x-ms-documentdb-partitionkey": header})
        return self._cosmos_ok(r, f"read {item_id} from {db}/{container}").json(), header

    def _cosmos_ready(self, b: Any) -> bool:
        """The health probe says ready; an emulator without one is ready once the gateway answers ``GET /``."""
        health = getattr(b.proc, "ports", {}).get("health") if b.proc is not None else None
        if health:
            try:
                return http("GET", f"http://127.0.0.1:{health}/ready", timeout=2).status == 200
            except ServiceError:
                pass
        try:
            return self.cosmos_request("GET", "").status == 200
        except ServiceError:
            return False

    # -- inventory, seed, snapshots -----------------------------------------
    def _cosmos_inventory(self) -> dict[str, list[dict[str, Any]]]:
        inv: dict[str, list[dict[str, Any]]] = {"cosmos_databases": [], "cosmos_containers": [], "cosmos_items": []}
        for db in self._cosmos_databases():
            conts = self._cosmos_containers(db)
            inv["cosmos_databases"].append({"name": db, "containers": len(conts)})
            for c, pk in sorted(conts.items()):
                items = sorted(self._cosmos_items(db, c), key=lambda i: str(i.get("id")))
                inv["cosmos_containers"].append({"database": db, "name": c, "partition_key": pk, "items": len(items)})
                inv["cosmos_items"] += [{"database": db, "container": c, "id": i.get("id"), "data": _clean(i)}
                                        for i in items]
        return inv

    def _cosmos_seed(self, seed: Mapping[str, Any]) -> None:
        for db, containers in seed.items():
            self._cosmos_create_db(db)
            for name, spec in (containers or {}).items():
                spec = {"items": spec} if isinstance(spec, (list, tuple)) else (spec or {})
                pk = spec.get("partition_key", "/id")
                self._cosmos_create_container(db, name, pk)
                for item in spec.get("items") or []:
                    self._cosmos_upsert(db, name, item, pk)

    def _cosmos_capture(self) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        for db in self._cosmos_databases():
            snap[db] = {}
            for c, pk in self._cosmos_containers(db).items():
                items = {(i["id"], self._cosmos_pk_header(pk, i)): i for i in self._cosmos_items(db, c)}
                snap[db][c] = {"partition_key": pk, "items": items}
        return snap

    def _cosmos_restore(self, snap: Mapping[str, Any]) -> None:
        have = set(self._cosmos_databases())
        for db in have - set(snap):
            self._cosmos_delete_db(db)
        for db, conts in snap.items():
            if db not in have:
                self._cosmos_create_db(db)
            current = self._cosmos_containers(db) if db in have else {}
            for c in set(current) - set(conts):
                self._cosmos_delete_container(db, c)
            for c, spec in conts.items():
                if c in current and current[c] != spec["partition_key"]:
                    self._cosmos_delete_container(db, c)
                    del current[c]
                if c not in current:
                    self._cosmos_create_container(db, c, spec["partition_key"])
                now = {} if c not in current else {(i["id"], self._cosmos_pk_header(spec["partition_key"], i)): i
                                                   for i in self._cosmos_items(db, c)}
                for item_id, pk in set(now) - set(spec["items"]):
                    self._cosmos_delete_item(db, c, item_id, pk)
                for k, item in spec["items"].items():
                    if k not in now or now[k].get("_etag") != item.get("_etag"):
                        spec["items"][k] = {**item, **self._cosmos_upsert(db, c, item, spec["partition_key"])}

    # -- tools ---------------------------------------------------------------
    @tool
    def cosmos_list_databases(self, s: State) -> list[str]:
        """List the Cosmos DB databases."""
        return self._cosmos_databases()

    @tool(mutating=True)
    def cosmos_create_database(self, s: State, name: str) -> dict[str, Any]:
        """Create a Cosmos DB database."""
        self._cosmos_create_db(name)
        return {"name": name}

    @tool(mutating=True, risk="data")
    def cosmos_delete_database(self, s: State, name: str) -> dict[str, Any]:
        """Delete a database with all its containers and items."""
        self._cosmos_delete_db(name)
        return {"deleted": name}

    @tool
    def cosmos_list_containers(self, s: State, database: str) -> list[dict[str, Any]]:
        """List a database's containers and their partition key paths."""
        return [{"name": c, "partition_key": pk} for c, pk in sorted(self._cosmos_containers(database).items())]

    @tool(mutating=True)
    def cosmos_create_container(self, s: State, database: str, name: str, partition_key: str = "/id") -> dict[str, Any]:
        """Create a container partitioned on a path like "/customer" (default "/id")."""
        self._cosmos_create_container(database, name, partition_key)
        return {"database": database, "name": name, "partition_key": partition_key}

    @tool(mutating=True, risk="data")
    def cosmos_delete_container(self, s: State, database: str, name: str) -> dict[str, Any]:
        """Delete a container and all its items."""
        self._cosmos_delete_container(database, name)
        return {"deleted": f"{database}/{name}"}

    @tool(mutating=True)
    def cosmos_upsert_item(self, s: State, database: str, container: str, item: dict[str, Any]) -> dict[str, Any]:
        """Create or replace an item (a JSON document with a string "id")."""
        return _clean(self._cosmos_upsert(database, container, item, self._cosmos_pk_path(database, container)))

    @tool
    def cosmos_get_item(self, s: State, database: str, container: str, id: str,
                        partition_key: Any = None) -> dict[str, Any]:
        """Read one item by id (and its partition key value, if the container isn't partitioned on /id)."""
        return _clean(self._cosmos_find(database, container, id, partition_key)[0])

    @tool
    def cosmos_query(self, s: State, database: str, container: str, query: str = "SELECT * FROM c",
                     parameters: dict[str, Any] | None = None, limit: int = 100) -> list[Any]:
        """Run a Cosmos DB SQL query, e.g. "SELECT * FROM c WHERE c.status = @s" with parameters={"@s": "open"}."""
        params = [{"name": k if k.startswith("@") else "@" + k, "value": v} for k, v in (parameters or {}).items()]
        path = f"dbs/{_seg(database, 'database')}/colls/{_seg(container, 'container')}/docs"
        body = {"query": query, "parameters": params}
        rows = self._cosmos_pages("POST", path, "Documents", body, self._cosmos_query_headers())
        if rows is None:  # say why
            raise tool_error(self.cosmos_request("POST", path, body, self._cosmos_query_headers()),
                             f"query {database}/{container}")
        return [_clean(r) if isinstance(r, dict) else r for r in rows[:max(1, min(limit, 1000))]]

    @tool(mutating=True, risk="data")
    def cosmos_delete_item(self, s: State, database: str, container: str, id: str,
                           partition_key: Any = None) -> dict[str, Any]:
        """Delete one item by id (and partition key value, if the container isn't partitioned on /id)."""
        _, header = self._cosmos_find(database, container, id, partition_key)
        self._cosmos_delete_item(database, container, id, header)
        return {"deleted": {"database": database, "container": container, "id": id}}


__all__ = ["COSMOS_IMAGE", "COSMOS_KEY", "CosmosMixin", "cosmos_authorization", "cosmos_connection_string",
           "cosmos_resource"]
