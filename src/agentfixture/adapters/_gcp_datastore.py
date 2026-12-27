"""Datastore for the Google Cloud adapter: Firestore in Datastore mode on Google's emulator, over its REST API.

A mixin of ``GCP`` (see ``gcp.py``): values and keys, the REST calls, the inventory, snapshots and the
``datastore_*`` tools. The emulator is ``gcloud emulators firestore start --database-mode=datastore-mode``,
which Google recommends over the legacy Datastore emulator; both speak the same API.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any, Literal, Mapping, Sequence

from ..sdk.component import State, ToolError, tool

if TYPE_CHECKING:
    from ._cloud import Response

DsOp = Literal["==", "!=", "<", "<=", ">", ">=", "in", "not-in"]
_DS_OPS = {"==": "EQUAL", "!=": "NOT_EQUAL", "<": "LESS_THAN", "<=": "LESS_THAN_OR_EQUAL", ">": "GREATER_THAN",
           ">=": "GREATER_THAN_OR_EQUAL", "in": "IN", "not-in": "NOT_IN"}
_INDEXED_MAX = 1500  # bytes; longer strings must be excluded from indexes, or the write is rejected
_BATCH = 500  # mutations per commit (Datastore's limit)


def to_ds_value(v: Any) -> dict[str, Any]:
    """A plain Python value as a Datastore REST ``Value`` (dicts become embedded entities)."""
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, (bytes, bytearray)):
        return {"blobValue": base64.b64encode(bytes(v)).decode(), "excludeFromIndexes": True}
    if isinstance(v, Mapping):
        return {"entityValue": {"properties": {str(k): to_ds_value(x) for k, x in v.items()}}}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [to_ds_value(x) for x in v]}}
    s = str(v)
    return {"stringValue": s, **({"excludeFromIndexes": True} if len(s.encode()) > _INDEXED_MAX else {})}


def from_ds_value(v: Mapping[str, Any]) -> Any:
    """A Datastore REST ``Value`` as a plain value: keys become paths (``"Customer:c1/Order:7"``), blobs stay
    base64, timestamps stay strings."""
    if "entityValue" in v:
        return {k: from_ds_value(x) for k, x in (v["entityValue"].get("properties") or {}).items()}
    if "arrayValue" in v:
        return [from_ds_value(x) for x in (v["arrayValue"].get("values") or [])]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "keyValue" in v:
        return key_path(v["keyValue"])
    if "geoPointValue" in v:
        return dict(v["geoPointValue"])
    for k in ("booleanValue", "doubleValue", "stringValue", "timestampValue", "blobValue"):
        if k in v:
            return v[k]
    return None


def _elem_id(e: Mapping[str, Any]) -> str | int | None:
    if "name" in e:
        return str(e["name"])
    if "id" in e:
        return int(e["id"])
    return None


def key_path(key: Mapping[str, Any]) -> str:
    """``Customer:c1/Order:5629499534213120``: each element's kind and name (or numeric id)."""
    return "/".join(f"{e.get('kind', '')}:{_elem_id(e)}" for e in key.get("path") or [])


def _path_elements(path: str) -> list[dict[str, Any]]:
    """A ``Kind:name/Kind:123`` path as key path elements (all-digit ids are numeric ids)."""
    out = []
    for part in (p for p in path.strip("/").split("/") if p):
        kind, sep, ident = part.partition(":")
        if not sep or not kind or not ident:
            raise ToolError("invalid_arguments", f"parent {path!r} must look like 'Kind:name' or 'Kind:name/Kind:123'")
        out.append({"kind": kind, **({"id": ident} if ident.isdigit() else {"name": ident})})
    return out


def _ident(e: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(e.get("kind", "")), "id" if "id" in e else "name", str(e.get("id", e.get("name", ""))))


class DatastoreMixin:
    """The Datastore part of ``GCP``."""

    if TYPE_CHECKING:
        project: str
        _backends: dict[str, Any]

        def _call(self, service: str, method: str, path: str, body: Any = None, what: str = "",
                  query: Any = None, raw: bytes | None = None, headers: Mapping[str, str] | None = None,
                  missing_ok: bool = False) -> Response: ...

    # -- REST --------------------------------------------------------------
    def _ds(self, verb: str, body: Mapping[str, Any], what: str) -> dict[str, Any]:
        return self._call("datastore", "POST", f"/v1/projects/{self.project}:{verb}", dict(body), what).json()

    def _ds_key(self, kind: str, key: str | int | None, namespace: str = "", parent: str = "") -> dict[str, Any]:
        elem: dict[str, Any] = {"kind": kind}
        if isinstance(key, bool):
            raise ToolError("invalid_arguments", "key must be a name (string) or a numeric id")
        if isinstance(key, int):
            elem["id"] = str(key)
        elif key not in (None, ""):
            elem["name"] = str(key)
        out: dict[str, Any] = {"path": [*_path_elements(parent), elem]}
        if namespace:
            out["partitionId"] = {"namespaceId": namespace}
        return out

    def _ds_run(self, query: Mapping[str, Any], namespace: str = "", limit: int | None = None) -> list[dict[str, Any]]:
        """Every result of a query (entity results: ``entity``, ``version``), following cursors."""
        out: list[dict[str, Any]] = []
        q = dict(query)
        while True:
            if limit:
                q["limit"] = limit - len(out)
            body: dict[str, Any] = {"query": q}
            if namespace:
                body["partitionId"] = {"namespaceId": namespace}
            batch = self._ds("runQuery", body, f"query {q.get('kind') or 'entities'}").get("batch") or {}
            got = batch.get("entityResults") or []
            out += got
            if (not got or batch.get("moreResults") == "NO_MORE_RESULTS" or not batch.get("endCursor")
                    or (limit and len(out) >= limit)):
                return out[:limit] if limit else out
            q["startCursor"] = batch["endCursor"]

    def _ds_namespaces(self) -> list[str]:
        rows = self._ds_run({"kind": [{"name": "__namespace__"}]})
        return sorted({str(r["entity"]["key"]["path"][-1].get("name", "")) for r in rows})

    def _ds_all(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Every entity in every namespace, keyed by (namespace, path)."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for ns in self._ds_namespaces() or [""]:
            for r in self._ds_run({}, ns):
                key = r["entity"]["key"]
                if any(str(e.get("kind", "")).startswith("__") for e in key.get("path") or []):
                    continue
                out[(ns, json.dumps([_ident(e) for e in key["path"]]))] = r
        return out

    def _ds_commit(self, mutations: Sequence[Mapping[str, Any]], what: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for i in range(0, len(mutations), _BATCH):
            body = {"mode": "NON_TRANSACTIONAL", "mutations": list(mutations[i:i + _BATCH])}
            results += self._ds("commit", body, what).get("mutationResults") or []
        return results

    @staticmethod
    def _ds_row(entity: Mapping[str, Any]) -> dict[str, Any]:
        key = entity["key"]
        last = (key.get("path") or [{}])[-1]
        return {"namespace": (key.get("partitionId") or {}).get("namespaceId", ""), "kind": last.get("kind", ""),
                "key": _elem_id(last), "path": key_path(key),
                "data": from_ds_value({"entityValue": {"properties": entity.get("properties") or {}}})}

    # -- inventory, seed, snapshots -----------------------------------------
    def _ds_inventory(self) -> list[dict[str, Any]]:
        rows = [self._ds_row(r["entity"]) for r in self._ds_all().values()]
        return sorted(rows, key=lambda r: (r["namespace"], r["path"]))

    def _ds_seed(self, seed: Mapping[str, Any]) -> None:
        muts = []
        for kind, entities in seed.items():
            for name, data in (entities or {}).items():
                muts.append({"upsert": {"key": self._ds_key(kind, name),
                                        "properties": to_ds_value(dict(data or {}))["entityValue"]["properties"]}})
        if muts:
            self._ds_commit(muts, "seed Datastore")

    def _ds_capture(self) -> dict[tuple[str, str], dict[str, Any]]:
        return {k: {"entity": r["entity"], "version": r.get("version")} for k, r in self._ds_all().items()}

    def _ds_restore(self, want: dict[tuple[str, str], dict[str, Any]]) -> None:
        have = self._ds_all()
        deletes = [{"delete": have[k]["entity"]["key"]} for k in set(have) - set(want)]
        changed = [k for k, e in want.items() if k not in have or have[k].get("version") != e["version"]]
        if deletes:
            self._ds_commit(deletes, "restore Datastore")
        results = self._ds_commit([{"upsert": want[k]["entity"]} for k in changed], "restore Datastore")
        for k, res in zip(changed, results, strict=False):  # so restoring the same snapshot again skips them
            want[k]["version"] = res.get("version", want[k]["version"])

    # -- tools ---------------------------------------------------------------
    @tool
    def datastore_list_kinds(self, s: State, namespace: str = "") -> list[str]:
        """List the entity kinds that have entities (in the default namespace, or the one given)."""
        rows = self._ds_run({"projection": [{"property": {"name": "__key__"}}]}, namespace)
        return sorted({str(r["entity"]["key"]["path"][-1].get("kind", "")) for r in rows} - {""})

    @tool
    def datastore_get(self, s: State, kind: str, key: str | int, namespace: str = "", parent: str = "") -> dict[str, Any]:
        """Read one entity by kind and key (a name, or a numeric id). parent is an ancestor path like "Customer:c1"."""
        r = self._ds("lookup", {"keys": [self._ds_key(kind, key, namespace, parent)]}, f"read {kind} {key}")
        found = r.get("found") or []
        if not found:
            raise ToolError("not_found", f"No {kind} entity with key {key!r}", status=404)
        return self._ds_row(found[0]["entity"])

    @tool(mutating=True)
    def datastore_put(self, s: State, kind: str, data: dict[str, Any], key: str | int | None = None,
                      namespace: str = "", parent: str = "") -> dict[str, Any]:
        """Create or replace an entity. Without a key, a new entity gets a numeric id from Datastore."""
        entity = {"key": self._ds_key(kind, key, namespace, parent),
                  "properties": to_ds_value(dict(data))["entityValue"]["properties"]}
        verb = "upsert" if key not in (None, "") else "insert"
        res = self._ds_commit([{verb: entity}], f"write {kind}")
        if res and res[0].get("key"):
            entity["key"] = res[0]["key"]
        entity["key"].setdefault("partitionId", {})
        return self._ds_row(entity)

    @tool(mutating=True, risk="data")
    def datastore_delete(self, s: State, kind: str, key: str | int, namespace: str = "",
                         parent: str = "") -> dict[str, Any]:
        """Delete one entity (deleting one that doesn't exist is not an error)."""
        k = self._ds_key(kind, key, namespace, parent)
        self._ds_commit([{"delete": k}], f"delete {kind} {key}")
        return {"deleted": key_path(k)}

    @tool
    def datastore_query(self, s: State, kind: str, field: str = "", op: DsOp = "==", value: Any = None,
                        limit: int = 100, namespace: str = "") -> list[dict[str, Any]]:
        """List entities of a kind, or those where a property compares to a value, e.g. tier == "gold"."""
        q: dict[str, Any] = {"kind": [{"name": kind}]}
        if field:
            v = {"arrayValue": {"values": [to_ds_value(x) for x in value]}} if op in ("in", "not-in") and isinstance(
                value, (list, tuple)) else to_ds_value(value)
            v.pop("excludeFromIndexes", None)
            q["filter"] = {"propertyFilter": {"property": {"name": field}, "op": _DS_OPS[op], "value": v}}
        return [self._ds_row(r["entity"]) for r in self._ds_run(q, namespace, max(1, min(limit, 1000)))]


__all__ = ["DatastoreMixin", "from_ds_value", "key_path", "to_ds_value"]
