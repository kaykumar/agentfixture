"""A SQL database for agents, backed by SQLite, with read-only queries by default.

Use it as a stand-in for your production database: load your schema and some
seed rows, and the agent can query it without touching real data.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..sdk import Component, State, ToolError, tool


class SQLDatabase(Component):
    """A SQL database (SQLite dialect): list tables, run read-only queries, optionally write."""

    kind = "database"
    view_kind = "table"
    resources = []

    def __init__(self, schema: str = "", seed_sql: str = "", *, name: str = "db", allow_writes: bool = False, **kw: Any):
        super().__init__(name, **kw)
        self.schema = schema
        self.seed_sql = seed_sql
        self.allow_writes = allow_writes
        self._db: sqlite3.Connection | None = None
        self._db_snaps: dict[str, sqlite3.Connection] = {}
        self.examples = self.examples or [("list_tables", {})]

    def __deepcopy__(self, memo: dict[int, Any]) -> "SQLDatabase":
        import copy

        other = copy.copy(self)
        other._db = None
        other._db_snaps = {}
        other._store = None
        other._tools = dict(self._tools)
        other.examples = list(self.examples)
        return other

    # -- lifecycle ---------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        super().provision(ctx)
        self._db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        try:
            if self.schema:
                self._db.executescript(self.schema)
            if self.seed_sql:
                self._db.executescript(self.seed_sql)
        except sqlite3.Error as e:
            raise ValueError(f"SQLDatabase {self.name!r}: schema or seed failed: {e}") from e

    def snapshot(self) -> str:
        sid = super().snapshot()
        copy_conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        assert self._db is not None
        self._db.backup(copy_conn)
        self._db_snaps[sid] = copy_conn
        return sid

    def restore(self, snapshot_id: str) -> None:
        super().restore(snapshot_id)
        assert self._db is not None
        self._db_snaps[snapshot_id].backup(self._db)

    def dump(self) -> dict[str, Any]:
        out = super().dump()
        if self._db is None:
            return out
        tables = {}
        for (t,) in self._db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            rows = self._db.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall()
            tables[t] = [list(r) for r in rows]
        out["sql"] = tables
        return out

    def teardown(self) -> None:
        super().teardown()
        if self._db:
            self._db.close()
            self._db = None

    # -- helpers -----------------------------------------------------------
    def sql(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        """Run SQL directly (for checks and tests; not logged as an agent action)."""
        assert self._db is not None, "Use inside a run"
        return self._db.execute(query, params).fetchall()

    # -- tools -------------------------------------------------------------
    @tool
    def list_tables(self, s: State) -> list[str]:
        """List the tables in the database."""
        assert self._db is not None
        return [r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]

    @tool
    def describe_table(self, s: State, table: str) -> list[dict[str, Any]]:
        """Show a table's columns and types."""
        assert self._db is not None
        cols = self._db.execute("SELECT name, type, \"notnull\", pk FROM pragma_table_info(?)", (table,)).fetchall()
        if not cols:
            raise ToolError("table_not_found", f"No table {table!r}. Use list_tables.")
        return [{"column": c[0], "type": c[1], "not_null": bool(c[2]), "primary_key": bool(c[3])} for c in cols]

    @tool
    def query(self, s: State, sql: str, limit: int = 200) -> dict[str, Any]:
        """Run a read-only SQL query (SELECT or WITH) and return the rows."""
        assert self._db is not None
        self._db.execute("PRAGMA query_only = ON")
        try:
            cur = self._db.execute(sql)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(max(1, min(limit, 1000)) + 1)
        except sqlite3.Error as e:
            raise ToolError("sql_error", str(e)) from None
        finally:
            self._db.execute("PRAGMA query_only = OFF")
        truncated = len(rows) > limit
        return {"columns": cols, "rows": [list(r) for r in rows[:limit]], "row_count": min(len(rows), limit), "truncated": truncated}

    @tool(mutating=True, risk="data")
    def execute(self, s: State, sql: str) -> dict[str, Any]:
        """Run one SQL statement that changes data (INSERT, UPDATE, DELETE). Only if writes are allowed."""
        assert self._db is not None
        if not self.allow_writes:
            raise ToolError("writes_disabled", "This database is read-only for you.")
        try:
            cur = self._db.execute(sql)
        except sqlite3.Error as e:
            raise ToolError("sql_error", str(e)) from None
        return {"rows_affected": cur.rowcount}

    def describe(self) -> list[str]:
        if self._db is None:
            return []
        names = [r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        out = []
        for t in names:
            (n,) = self._db.execute('SELECT COUNT(*) FROM "' + t.replace('"', '""') + '"').fetchone()
            out.append(f"table {t}: {n} rows")
        return out
