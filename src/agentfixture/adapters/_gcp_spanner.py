"""Spanner for the Google Cloud adapter, on Google's Cloud Spanner emulator.

A mixin of ``GCP`` (see ``gcp.py``). The emulator serves gRPC (port 9010), which client libraries use through
``SPANNER_EMULATOR_HOST``, and the same API as REST (port 9020), which the adapter's tools use with the
standard library: one instance, created when the run starts, holding the databases.
"""

from __future__ import annotations

import base64
import json
import re
import time
from typing import TYPE_CHECKING, Any, Mapping, Sequence
from urllib.parse import quote

from ..sdk.component import State, ToolError, tool
from ._cloud import tool_error

if TYPE_CHECKING:
    from ._cloud import Response

EMULATOR_CONFIG = "emulator-config"
_DB_RE = re.compile(r"^[a-z][a-z0-9_\-]{0,28}[a-z0-9]$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_MUTATIONS = 20000  # values per commit, well under Spanner's 80,000 mutation limit


def decode(value: Any, type_: Mapping[str, Any]) -> Any:
    """A value from a Spanner ResultSet as plain JSON: INT64 as int, FLOAT64 as float, JSON parsed; BYTES stay
    base64, NUMERIC, DATE and TIMESTAMP stay strings."""
    if value is None:
        return None
    code = type_.get("code")
    if code == "INT64":
        return int(value)
    if code in ("FLOAT64", "FLOAT32"):
        return float(value)
    if code == "ARRAY":
        return [decode(v, type_.get("arrayElementType") or {}) for v in value]
    if code == "STRUCT":
        fields = (type_.get("structType") or {}).get("fields") or []
        return {f.get("name") or str(i): decode(v, f.get("type") or {}) for i, (f, v) in enumerate(zip(fields, value,
                                                                                                         strict=False))}
    if code == "JSON" and isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def param(v: Any) -> tuple[Any, dict[str, Any]]:
    """A plain Python value as a Spanner query parameter: (JSON value, type)."""
    if v is None:
        return None, {"code": "STRING"}
    if isinstance(v, bool):
        return v, {"code": "BOOL"}
    if isinstance(v, int):
        return str(v), {"code": "INT64"}
    if isinstance(v, float):
        return v, {"code": "FLOAT64"}
    if isinstance(v, (bytes, bytearray)):
        return base64.b64encode(bytes(v)).decode(), {"code": "BYTES"}
    if isinstance(v, Mapping):
        return json.dumps(v), {"code": "JSON"}
    if isinstance(v, (list, tuple)):
        items = [param(x) for x in v]
        elem = next((t for x, t in items if x is not None), {"code": "STRING"})
        return [x for x, _ in items], {"code": "ARRAY", "arrayElementType": elem}
    return str(v), {"code": "STRING"}


def cell(v: Any, spanner_type: str) -> Any:
    """A plain value for a column of ``spanner_type`` (``INT64``, ``STRING(MAX)``, ``ARRAY<INT64>``...), as
    a mutation value."""
    t = spanner_type.upper().strip()
    if v is None:
        return None
    if t.startswith("ARRAY<"):
        return [cell(x, t[6:-1]) for x in v]
    if t == "INT64":
        return str(int(v))
    if t in ("FLOAT64", "FLOAT32"):
        return float(v)
    if t == "BOOL":
        return bool(v)
    if t.startswith("BYTES"):
        return base64.b64encode(v if isinstance(v, (bytes, bytearray)) else str(v).encode()).decode()
    if t == "JSON":
        return v if isinstance(v, str) else json.dumps(v)
    return str(v)


def _quote_ident(name: str) -> str:
    return name if _IDENT.match(name) else "`" + name.replace("`", "") + "`"


class SpannerMixin:
    """The Spanner part of ``GCP``."""

    if TYPE_CHECKING:
        project: str
        spanner_instance: str
        _backends: dict[str, Any]

        def _call(self, service: str, method: str, path: str, body: Any = None, what: str = "",
                  query: Any = None, raw: bytes | None = None, headers: Mapping[str, str] | None = None,
                  missing_ok: bool = False) -> Response: ...

    _sp_sessions: dict[str, str]

    # -- REST --------------------------------------------------------------
    @property
    def _sp_inst(self) -> str:
        return f"projects/{self.project}/instances/{self.spanner_instance}"

    def _sp_db(self, name: str) -> str:
        if not _DB_RE.match(name or ""):
            raise ToolError("invalid_arguments", f"{name!r} isn't a valid database id (2-30 lowercase letters, "
                            "digits, _ and -, starting with a letter)")
        return f"{self._sp_inst}/databases/{name}"

    def _sp(self, method: str, path: str, body: Any = None, what: str = "", missing_ok: bool = False) -> Response:
        return self._call("spanner", method, "/v1/" + path, body, what, missing_ok=missing_ok)

    def _sp_wait(self, op: Mapping[str, Any], what: str, timeout: float = 60.0) -> dict[str, Any]:
        """Wait for a long-running operation (the emulator finishes most at once)."""
        deadline = time.monotonic() + timeout
        while not op.get("done"):
            if time.monotonic() > deadline:
                raise ToolError("emulator_error", f"{what}: still running after {timeout:.0f}s")
            time.sleep(0.1)
            op = self._sp("GET", op["name"], what=what).json()
        if op.get("error"):
            err = op["error"]
            raise ToolError("invalid_request", f"{what}: {err.get('message') or err}"[:400])
        return dict(op)

    def _sp_ensure_instance(self) -> None:
        """Create the adapter's instance unless it exists (an emulator someone else runs may have it)."""
        if self._sp("GET", self._sp_inst, what="read instance", missing_ok=True).ok:
            return
        body = {"instanceId": self.spanner_instance,
                "instance": {"config": f"projects/{self.project}/instanceConfigs/{EMULATOR_CONFIG}",
                             "displayName": self.spanner_instance, "nodeCount": 1}}
        self._sp_wait(self._sp("POST", f"projects/{self.project}/instances", body, "create instance").json(),
                      "create instance")

    def _sp_databases(self) -> list[str]:
        out, token = [], ""
        while True:
            path = f"{self._sp_inst}/databases" + (f"?pageToken={quote(token)}" if token else "")
            data = self._sp("GET", path, what="list databases").json()
            out += [d["name"].rsplit("/", 1)[-1] for d in data.get("databases") or []]
            token = data.get("nextPageToken", "")
            if not token:
                return sorted(out)

    def _sp_create_db(self, name: str, ddl: Sequence[str] = ()) -> None:
        path = self._sp_db(name).rsplit("/", 1)[0]  # .../databases
        op = self._sp("POST", path, {"createStatement": f"CREATE DATABASE `{name}`", "extraStatements": list(ddl)},
                      f"create database {name}").json()
        self._sp_wait(op, f"create database {name}")

    def _sp_drop_db(self, name: str) -> None:
        self._sp("DELETE", self._sp_db(name), what=f"drop database {name}")
        self._sp_sessions.pop(name, None)

    def _sp_ddl(self, name: str) -> list[str]:
        return list(self._sp("GET", self._sp_db(name) + "/ddl", what=f"read schema of {name}").json().get(
            "statements") or [])

    def _sp_update_ddl(self, name: str, statements: Sequence[str]) -> None:
        op = self._sp("PATCH", self._sp_db(name) + "/ddl", {"statements": list(statements)},
                      f"change schema of {name}").json()
        self._sp_wait(op, f"change schema of {name}")

    def _sp_session(self, db: str) -> str:
        if db not in self._sp_sessions:
            r = self._sp("POST", self._sp_db(db) + "/sessions", {}, f"open a session on {db}").json()
            self._sp_sessions[db] = r["name"]
        return self._sp_sessions[db]

    def _sp_on_session(self, db: str, verb: str, body: Mapping[str, Any], what: str) -> dict[str, Any]:
        """A session call. A session the emulator forgot is opened again, and a single-use commit that was
        aborted (the emulator runs one read-write transaction at a time) is retried."""
        retry_abort = verb == "commit" and "singleUseTransaction" in body
        attempt = 0
        while True:
            r = self._call("spanner", "POST", f"/v1/{self._sp_session(db)}:{verb}", dict(body), what,
                           missing_ok=True)
            attempt += 1
            if r.status == 404 and "session" in r.text.lower() and attempt == 1:
                self._sp_sessions.pop(db, None)
                continue
            if r.status == 409 and "abort" in r.text.lower() and retry_abort and attempt < 5:
                time.sleep(0.2 * attempt)
                continue
            if not r.ok:
                raise tool_error(r, what)
            return r.json()

    def _sp_sql(self, db: str, sql: str, params: Mapping[str, Any] | None = None,
                transaction: Mapping[str, Any] | None = None, seqno: int = 0) -> dict[str, Any]:
        body: dict[str, Any] = {"sql": sql,
                                "transaction": dict(transaction or {"singleUse": {"readOnly": {"strong": True}}})}
        if params:
            enc = {k: param(v) for k, v in params.items()}
            body["params"] = {k: v for k, (v, _) in enc.items()}
            body["paramTypes"] = {k: t for k, (_, t) in enc.items()}
        if seqno:
            body["seqno"] = str(seqno)
        return self._sp_on_session(db, "executeSql", body, f"run SQL on {db}")

    @staticmethod
    def _sp_rows(rs: Mapping[str, Any]) -> list[dict[str, Any]]:
        fields = ((rs.get("metadata") or {}).get("rowType") or {}).get("fields") or []
        return [{f.get("name") or f"_{i}": decode(v, f.get("type") or {}) for i, (f, v) in enumerate(zip(fields, row,
                                                                                                         strict=False))}
                for row in rs.get("rows") or []]

    def _sp_commit(self, db: str, mutations: Sequence[Mapping[str, Any]], what: str) -> None:
        self._sp_on_session(db, "commit", {"singleUseTransaction": {"readWrite": {}}, "mutations": list(mutations)},
                            what)

    def _sp_tables(self, db: str) -> list[dict[str, Any]]:
        """Base tables, parents before their interleaved children: name, parent, columns ({name: type}, generated
        ones left out) and primary key."""
        try:
            rs = self._sp_sql(db, "SELECT table_name, parent_table_name FROM information_schema.tables "
                                  "WHERE table_schema = '' AND table_type = 'BASE TABLE'")
        except ToolError:  # an emulator without TABLE_TYPE (no views)
            rs = self._sp_sql(db, "SELECT table_name, parent_table_name FROM information_schema.tables "
                                  "WHERE table_schema = ''")
        parents = {r["table_name"]: r["parent_table_name"] or "" for r in self._sp_rows(rs)}
        cols = self._sp_rows(self._sp_sql(db, "SELECT table_name, column_name, spanner_type, is_generated "
                                              "FROM information_schema.columns WHERE table_schema = '' "
                                              "ORDER BY table_name, ordinal_position"))
        keys = self._sp_rows(self._sp_sql(db, "SELECT table_name, column_name FROM information_schema.index_columns "
                                              "WHERE table_schema = '' AND index_name = 'PRIMARY_KEY' "
                                              "ORDER BY table_name, ordinal_position"))

        def depth(t: str) -> int:
            n = 0
            while parents.get(t):
                t, n = parents[t], n + 1
            return n

        out = []
        for t in sorted(parents, key=lambda t: (depth(t), t)):
            out.append({"name": t, "parent": parents[t],
                        "columns": {c["column_name"]: c["spanner_type"] for c in cols
                                    if c["table_name"] == t and (c.get("is_generated") or "NEVER") == "NEVER"},
                        "primary_key": [k["column_name"] for k in keys if k["table_name"] == t]})
        return out

    def _sp_read(self, db: str, table: Mapping[str, Any]) -> tuple[list[Any], dict[str, Any]]:
        """All rows of a table in primary-key order: (raw rows as the API returns them, the result set)."""
        cols = ", ".join(_quote_ident(c) for c in table["columns"])
        order = ", ".join(_quote_ident(c) for c in table["primary_key"])
        rs = self._sp_sql(db, f"SELECT {cols} FROM {_quote_ident(table['name'])}" + (f" ORDER BY {order}" if order
                                                                                       else ""))
        return list(rs.get("rows") or []), rs

    # -- inventory, seed, snapshots -----------------------------------------
    def _sp_inventory(self) -> dict[str, list[dict[str, Any]]]:
        inv: dict[str, list[dict[str, Any]]] = {"spanner_databases": [], "spanner_tables": [], "spanner_rows": []}
        for db in self._sp_databases():
            tables = self._sp_tables(db)
            inv["spanner_databases"].append({"database": db, "tables": len(tables)})
            for t in tables:
                _, rs = self._sp_read(db, t)
                rows = self._sp_rows(rs)
                inv["spanner_tables"].append({"database": db, "table": t["name"], "columns": t["columns"],
                                              "primary_key": t["primary_key"], "rows": len(rows)})
                inv["spanner_rows"] += [{"database": db, "table": t["name"], "data": r} for r in rows]
        inv["spanner_tables"].sort(key=lambda r: (r["database"], r["table"]))
        return inv

    def _sp_seed(self, seed: Mapping[str, Any]) -> None:
        for db, spec in seed.items():
            spec = spec or {}
            self._sp_create_db(db, list(spec.get("ddl") or []))
            types = {t["name"]: t["columns"] for t in self._sp_tables(db)}
            muts = []
            for table, rows in (spec.get("rows") or {}).items():
                if table not in types:
                    raise ValueError(f"Spanner seed: database {db!r} has no table {table!r} (add it to ddl)")
                for row in rows or []:
                    cols = list(row)
                    muts.append({"insert": {"table": table, "columns": cols,
                                            "values": [[cell(row[c], types[table].get(c, "STRING")) for c in cols]]}})
            if muts:
                self._sp_commit(db, muts, f"seed {db}")

    def _sp_capture(self) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        for db in self._sp_databases():
            tables = self._sp_tables(db)
            snap[db] = {"ddl": self._sp_ddl(db), "tables": [(t, self._sp_read(db, t)[0]) for t in tables]}
        return snap

    def _sp_restore(self, snap: Mapping[str, Any]) -> None:
        have = set(self._sp_databases())
        for db in have - set(snap):
            self._sp_drop_db(db)
        for db, spec in snap.items():
            fresh = db not in have or self._sp_ddl(db) != spec["ddl"]
            if db in have and fresh:
                self._sp_drop_db(db)  # the schema changed: start the database again
            if fresh:
                self._sp_create_db(db, spec["ddl"])
            changed: set[str] = set()
            for t, rows in spec["tables"]:
                if fresh or t["parent"] in changed or self._sp_read(db, t)[0] != rows:
                    changed.add(t["name"])  # a changed parent's children are rewritten too (deletes cascade)
            if not changed:
                continue
            ordered = [(t, rows) for t, rows in spec["tables"] if t["name"] in changed]
            muts: list[dict[str, Any]] = [] if fresh else [
                {"delete": {"table": t["name"], "keySet": {"all": True}}} for t, _ in reversed(ordered)]
            for t, rows in ordered:
                for i in range(0, len(rows), max(1, _MAX_MUTATIONS // max(1, len(t["columns"])))):
                    chunk = rows[i:i + max(1, _MAX_MUTATIONS // max(1, len(t["columns"])))]
                    muts.append({"insert": {"table": t["name"], "columns": list(t["columns"]), "values": chunk}})
            self._sp_commit(db, muts, f"restore {db}")

    # -- tools ---------------------------------------------------------------
    @tool
    def spanner_list_databases(self, s: State) -> list[dict[str, Any]]:
        """List the Spanner databases in the instance, with their tables."""
        return [{"database": db, "tables": [t["name"] for t in self._sp_tables(db)]} for db in self._sp_databases()]

    @tool(mutating=True)
    def spanner_create_database(self, s: State, name: str, ddl: list[str] | None = None) -> dict[str, Any]:
        """Create a database, optionally with DDL statements such as CREATE TABLE ... PRIMARY KEY (...)."""
        self._sp_create_db(name, ddl or [])
        return {"database": name, "tables": [t["name"] for t in self._sp_tables(name)]}

    @tool(mutating=True, risk="data")
    def spanner_drop_database(self, s: State, name: str) -> dict[str, Any]:
        """Drop a database and all its data."""
        self._sp_drop_db(name)
        return {"dropped": name}

    @tool(mutating=True, risk="data")
    def spanner_update_ddl(self, s: State, database: str, statements: list[str]) -> dict[str, Any]:
        """Change a database's schema: CREATE/ALTER/DROP TABLE, CREATE INDEX..."""
        self._sp_update_ddl(database, statements)
        return {"database": database, "ddl": self._sp_ddl(database)}

    @tool
    def spanner_list_tables(self, s: State, database: str) -> list[dict[str, Any]]:
        """List a database's tables with their columns (name: type) and primary key."""
        return [{"name": t["name"], "columns": t["columns"], "primary_key": t["primary_key"],
                 **({"parent": t["parent"]} if t["parent"] else {})} for t in self._sp_tables(database)]

    @tool
    def spanner_query(self, s: State, database: str, sql: str, params: dict[str, Any] | None = None,
                      limit: int = 1000) -> list[dict[str, Any]]:
        """Run a read-only SQL query (strong read). Use @name in the SQL with params={"name": value}."""
        return self._sp_rows(self._sp_sql(database, sql, params))[:max(1, limit)]

    @tool(mutating=True, risk="data")
    def spanner_execute(self, s: State, database: str, sql: str,
                        params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run a DML statement (INSERT, UPDATE, DELETE) in a read-write transaction and commit it."""
        for attempt in range(5):
            txn = self._sp_on_session(database, "beginTransaction", {"options": {"readWrite": {}}},
                                      f"begin a transaction on {database}")
            try:
                rs = self._sp_sql(database, sql, params, {"id": txn["id"]}, seqno=1)
                self._sp_on_session(database, "commit", {"transactionId": txn["id"]}, f"commit on {database}")
            except ToolError as e:
                if "ABORTED" in e.message and attempt < 4:  # another read-write transaction held the database
                    time.sleep(0.2 * (attempt + 1))
                    continue
                try:
                    self._sp_on_session(database, "rollback", {"transactionId": txn["id"]}, "roll back")
                except ToolError:  # already over; the first error is the one to report
                    pass
                raise
            return {"database": database, "row_count": int((rs.get("stats") or {}).get("rowCountExact", 0))}
        raise AssertionError("unreachable")  # pragma: no cover


__all__ = ["SpannerMixin", "cell", "decode", "param"]
