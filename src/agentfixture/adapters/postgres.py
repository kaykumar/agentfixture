"""Postgres: a real PostgreSQL server for the agent, with the same tools as the SQLite ``SQLDatabase``.

By default each run starts its own container (``postgres:16-alpine``). Give ``dsn=`` to use a
PostgreSQL server you already run on this machine instead; the adapter then works in a database of
its own that it creates and drops, and never touches the database the DSN names.

Snapshots are template databases: ``snapshot()`` copies the working database with
``CREATE DATABASE <snap> TEMPLATE <work>`` and ``restore()`` drops the working database and copies the
snapshot back. Agent code that connects through ``DATABASE_URL`` is disconnected while that happens.

Agent code reaches the database through a recording proxy (``record=True``, the default), so every
statement it runs over ``DATABASE_URL`` is in the action log too (``sql.postgres.INSERT`` and so on).

Needs the psycopg driver: ``pip install 'agentfixture[postgres]'``.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..recorder import Recorder
from ..sdk import Component, State, ToolError, tool
from .runtime import Container

LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1", "[::1]"}
_READ_TAGS = ("SELECT", "SHOW", "EXPLAIN", "VALUES", "TABLE")
_WRITE_TAGS = ("INSERT", "UPDATE", "DELETE", "MERGE")


def _psycopg() -> Any:
    try:
        import psycopg
    except ImportError:
        raise ImportError(
            "The Postgres adapter needs the psycopg driver. Install it with: pip install 'agentfixture[postgres]'"
        ) from None
    return psycopg


def dsn_hosts(dsn: str) -> list[str]:
    """The hosts a libpq connection string or ``postgres://`` URL points at (empty string = the default socket)."""
    hosts: list[str] = []
    if dsn.startswith(("postgres://", "postgresql://")):
        parts = urlsplit(dsn)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        for hp in netloc.split(","):
            hosts.append(hp[: hp.index("]") + 1] if hp.startswith("[") else hp.split(":")[0])
        query = parse_qs(parts.query)
        hosts += [h for v in query.get("host", []) + query.get("hostaddr", []) for h in v.split(",")]
    else:
        for item in dsn.split():
            key, _, value = item.partition("=")
            if key in ("host", "hostaddr"):
                hosts += value.strip("'").split(",")
    return [h.lower() for h in hosts] or [""]


def is_local_dsn(dsn: str) -> bool:
    """True if every host in ``dsn`` is this machine: a loopback address, ``localhost`` or a Unix socket."""
    return all(h in LOCAL_HOSTS or h.startswith("/") for h in dsn_hosts(dsn))


def _read_sql(value: str | os.PathLike[str]) -> str:
    if isinstance(value, os.PathLike) or (value.endswith(".sql") and "\n" not in value and Path(value).is_file()):
        return Path(value).read_text()
    return value


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def jsonable(v: Any) -> Any:
    """Turn a value psycopg returned into something JSON can carry."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() and abs(v) < 2**53 else float(v)
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    return str(v)


def is_mutating_tag(tag: str) -> bool:
    """Whether a statement's command tag (``"INSERT 0 3"``, ``"SELECT 2"``) means data or schema changed."""
    words = tag.split()
    if not words or words[0] in _READ_TAGS:
        return False
    if words[0] in _WRITE_TAGS:
        return words[-1] != "0"
    return True


class Postgres(Component):
    """A PostgreSQL database: list tables, run read-only queries, optionally write."""

    kind = "database"
    view_kind = "table"
    mode = "emulator"
    resources = []

    def __init__(self, schema: str | os.PathLike[str] = "", seed: str | os.PathLike[str] = "", *, name: str = "sql",
                 image: str = "postgres:16-alpine", dsn: str | None = None, allow_writes: bool = False,
                 seed_sql: str | None = None, user: str = "postgres", password: str = "ae_fake_postgres",
                 timeout: float = 60.0, docker: str = "docker", record: bool = True, **kw: Any):
        super().__init__(name, **kw)
        if dsn is not None and not is_local_dsn(dsn):
            raise ValueError(
                f"Postgres {self.name!r}: the dsn points at {', '.join(dsn_hosts(dsn))}. Only a server on this "
                "machine (localhost, 127.0.0.1, ::1 or a Unix socket) can be used, so a run never touches a real database."
            )
        self.schema = _read_sql(schema)
        self.seed_sql = _read_sql(seed_sql if seed_sql is not None else seed)
        self.image = image
        self.dsn = dsn
        self.allow_writes = allow_writes
        self.user = user
        self.password = password
        self.timeout = timeout
        self.docker = docker
        self.record = record  # log what agent code runs over DATABASE_URL, through a recording proxy
        self.examples = self.examples or [("list_tables", {})]
        self._reset_handles()

    def _reset_handles(self) -> None:
        self._container: Container | None = None
        self._admin: Any = None
        self._conn: Any = None
        self._base = ""
        self._work = ""
        self._snaps: dict[str, str] = {}
        self._final: dict[str, Any] | None = None
        self._last_mutating: bool | None = None
        self._recorder: Recorder | None = None
        self._proxy: Any = None

    def __deepcopy__(self, memo: dict[int, Any]) -> "Postgres":
        import copy

        other = copy.copy(self)
        other._tools = dict(self._tools)
        other.examples = list(self.examples)
        other._store = None
        other._ctx = None
        other._reset_handles()
        return other

    # -- lifecycle ---------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        pg = _psycopg()
        super().provision(ctx)
        self._final = None
        if self.dsn is None:
            self._container = Container(
                self.image, {"pg": 5432}, docker=self.docker, timeout=self.timeout,
                env={"POSTGRES_USER": self.user, "POSTGRES_PASSWORD": self.password, "POSTGRES_DB": "postgres"},
                command=["-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off"],
                ready=self._ready,
            )
            self._container.start()
            self._base = self._container_dsn(self._container)
        else:
            self._base = self.dsn
        self._work = f"af_{self.name}_{uuid.uuid4().hex[:8]}"
        self._admin = pg.connect(self._base, autocommit=True, connect_timeout=10)
        self._admin.execute(f"CREATE DATABASE {_ident(self._work)}")
        self._connect()
        try:
            if self.schema:
                self._conn.execute(self.schema)
            if self.seed_sql:
                self._conn.execute(self.seed_sql)
        except pg.Error as e:
            raise ValueError(f"Postgres {self.name!r}: schema or seed failed: {e}") from e
        if self.record:
            info = self._conn.info
            host, port = str(info.host or "localhost"), int(info.port or 5432)
            self._recorder = Recorder(ctx, self.name)
            self._proxy = self._recorder.postgres(f"{host}/.s.PGSQL.{port}" if host.startswith("/") else (host, port))

    def _container_dsn(self, c: Container) -> str:
        return (f"host=127.0.0.1 port={c.ports['pg']} user={self.user} password={self.password} "
                "dbname=postgres connect_timeout=5")

    def _ready(self, c: Container) -> bool:
        pg = _psycopg()
        try:
            pg.connect(self._container_dsn(c), connect_timeout=2).close()
        except pg.Error:
            return False
        return True

    def _work_dsn(self) -> str:
        return _psycopg().conninfo.make_conninfo(self._base, dbname=self._work)

    def _connect(self) -> None:
        self._conn = _psycopg().connect(self._work_dsn(), autocommit=True)

    def _disconnect_everyone(self) -> None:
        """Close our connection to the working database and end anyone else's (agent code, autovacuum)."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (self._work,),
        )

    def _admin_retry(self, sql: str) -> None:
        """Run a CREATE/DROP DATABASE, retrying briefly while a just-terminated session goes away."""
        pg = _psycopg()
        deadline = time.monotonic() + 10
        while True:
            try:
                self._admin.execute(sql)
                return
            except pg.errors.ObjectInUse:
                if time.monotonic() > deadline:
                    raise
                self._disconnect_everyone()
                time.sleep(0.1)

    def snapshot(self) -> str:
        sid = super().snapshot()
        snap = f"{self._work}_s{self._snap_n}"
        self._disconnect_everyone()
        try:
            self._admin_retry(f"CREATE DATABASE {_ident(snap)} TEMPLATE {_ident(self._work)}")
        finally:
            self._connect()
        self._snaps[sid] = snap
        return sid

    def restore(self, snapshot_id: str) -> None:
        super().restore(snapshot_id)
        snap = self._snaps[snapshot_id]
        self._disconnect_everyone()
        self._admin_retry(f"DROP DATABASE {_ident(self._work)}")
        self._admin_retry(f"CREATE DATABASE {_ident(self._work)} TEMPLATE {_ident(snap)}")
        self._connect()

    def stop(self) -> None:
        """Keep a copy of the final state (for reports), drop this run's databases and stop the server."""
        if self._recorder is not None:
            self._recorder.stop()
        if self._conn is not None:
            try:
                self._final = self.dump()
            except Exception:  # a dead server shouldn't stop the cleanup below
                self._final = None
        try:
            if self._admin is not None:
                if self._work and self._container is None:
                    self._disconnect_everyone()
                    for db in [self._work, *self._snaps.values()]:
                        self._admin_retry(f"DROP DATABASE IF EXISTS {_ident(db)}")
                self._admin.close()
        finally:
            if self._conn is not None:
                self._conn.close()
            if self._container is not None:
                self._container.stop()
            final = self._final
            self._reset_handles()
            self._final = final

    def environ(self) -> dict[str, str]:
        """``DATABASE_URL`` and the libpq ``PG*`` variables for this run's database (through the recording proxy
        when ``record`` is on)."""
        if not self._work:
            return {}
        info = _psycopg().conninfo.conninfo_to_dict(self._work_dsn())
        host = str(info.get("host") or "localhost")
        port = str(info.get("port") or "5432")
        if self._proxy is not None:
            host, port = self._proxy.host, str(self._proxy.port)
        user = str(info.get("user") or os.environ.get("USER", "postgres"))
        password = str(info.get("password") or "")
        auth = quote(user, safe="") + (":" + quote(password, safe="") if password else "")
        if host.startswith("/"):
            url = f"postgresql://{auth}@/{self._work}?host={quote(host, safe='')}&port={port}"
        else:
            url = f"postgresql://{auth}@{'[' + host + ']' if ':' in host else host}:{port}/{self._work}"
        out = {"DATABASE_URL": url, "PGHOST": host, "PGPORT": port, "PGUSER": user, "PGDATABASE": self._work}
        if password:
            out["PGPASSWORD"] = password
        return out

    # -- state -------------------------------------------------------------
    def _require(self) -> Any:
        if self._conn is None:
            raise RuntimeError(f"Postgres {self.name!r} isn't running; use it inside env.run()")
        return self._conn

    def _tables(self) -> list[tuple[str, str]]:
        return [tuple(r) for r in self._require().execute(
            "SELECT table_schema, table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE' "
            "AND table_schema NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2").fetchall()]

    @staticmethod
    def _label(schema: str, table: str) -> str:
        return table if schema == "public" else f"{schema}.{table}"

    def dump(self) -> dict[str, Any]:
        if self._conn is None:
            return dict(self._final or {})
        out = super().dump()
        tables = {}
        for schema, table in self._tables():
            rows = self._conn.execute(f"SELECT * FROM {_ident(schema)}.{_ident(table)}").fetchall()
            tables[self._label(schema, table)] = sorted(
                ([jsonable(v) for v in r] for r in rows), key=lambda r: json.dumps(r, default=str))
        out["sql"] = tables
        return out

    def sql(self, query: str, params: tuple[Any, ...] | dict[str, Any] | None = None) -> list[tuple[Any, ...]]:
        """Run SQL directly (for checks and tests; not logged as an agent action)."""
        cur = self._require().execute(query, params)
        return cur.fetchall() if cur.description else []

    def describe(self) -> list[str]:
        if self._conn is None:
            return [f"table {t}: {len(rows)} rows" for t, rows in (self._final or {}).get("sql", {}).items()]
        out = []
        for schema, table in self._tables():
            (n,) = self._conn.execute(f"SELECT COUNT(*) FROM {_ident(schema)}.{_ident(table)}").fetchone()
            out.append(f"table {self._label(schema, table)}: {n} rows")
        return out

    def _record(self, op: str, args: dict[str, Any], result: Any, err: ToolError | None, mutating: bool, actor: str) -> Any:
        # ``execute`` is declared mutating, but a statement that changed nothing (UPDATE 0, a SELECT) isn't logged as one.
        if op == "execute" and self._last_mutating is not None:
            mutating, self._last_mutating = self._last_mutating, None
        return super()._record(op, args, result, err, mutating, actor)

    # -- tools -------------------------------------------------------------
    @tool
    def list_tables(self, s: State) -> list[str]:
        """List the tables in the database (tables outside the public schema are shown as schema.table)."""
        return [self._label(sc, t) for sc, t in self._tables()]

    @tool
    def describe_table(self, s: State, table: str) -> list[dict[str, Any]]:
        """Show a table's columns and types."""
        schema, _, name = table.rpartition(".")
        cols = self._require().execute(
            """SELECT c.column_name, c.data_type, c.is_nullable = 'NO',
                      EXISTS (SELECT 1 FROM information_schema.table_constraints tc
                              JOIN information_schema.key_column_usage k
                                ON k.constraint_name = tc.constraint_name AND k.table_schema = tc.table_schema
                               AND k.table_name = tc.table_name
                              WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_schema = c.table_schema
                                AND tc.table_name = c.table_name AND k.column_name = c.column_name)
               FROM information_schema.columns c
               WHERE c.table_schema = %s AND c.table_name = %s ORDER BY c.ordinal_position""",
            (schema or "public", name),
        ).fetchall()
        if not cols:
            raise ToolError("table_not_found", f"No table {table!r}. Use list_tables.")
        return [{"column": c[0], "type": c[1], "not_null": bool(c[2]), "primary_key": bool(c[3])} for c in cols]

    @tool
    def query(self, s: State, sql: str, limit: int = 200) -> dict[str, Any]:
        """Run a read-only SQL query (one SELECT, WITH, SHOW or EXPLAIN statement) and return the rows."""
        pg = _psycopg()
        conn = self._require()
        limit = max(1, min(limit, 1000))
        try:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL statement_timeout = '30s'")
                cur = conn.execute(sql, prepare=True)  # prepared: exactly one statement, so no "COMMIT; DELETE ..."
                tag = cur.statusmessage or ""
                if tag.split()[:1] and tag.split()[0] not in _READ_TAGS:
                    raise ToolError("not_a_query", f"query only runs read-only statements (got {tag.split()[0]}).")
                cols = [d.name for d in cur.description or []]
                rows = cur.fetchmany(limit + 1) if cur.description else []
        except pg.Error as e:
            raise ToolError("sql_error", str(e).strip()) from None
        return {"columns": cols, "rows": [[jsonable(v) for v in r] for r in rows[:limit]],
                "row_count": min(len(rows), limit), "truncated": len(rows) > limit}

    @tool(mutating=True, risk="data")
    def execute(self, s: State, sql: str) -> dict[str, Any]:
        """Run SQL that changes data (INSERT, UPDATE, DELETE, DDL). Only if writes are allowed."""
        pg = _psycopg()
        conn = self._require()
        if not self.allow_writes:
            raise ToolError("writes_disabled", "This database is read-only for you.")
        try:
            with conn.transaction():
                cur = conn.execute(sql)
        except pg.Error as e:
            raise ToolError("sql_error", str(e).strip()) from None
        tag = cur.statusmessage or ""
        self._last_mutating = is_mutating_tag(tag)
        return {"rows_affected": max(cur.rowcount, 0), "status": tag}
