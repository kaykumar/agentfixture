"""SQLite-backed resource store with cheap snapshots, owned by the SDK."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator


class Store:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE r (kind TEXT NOT NULL, id TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL,"
            " PRIMARY KEY (kind, id))"
        )
        self._snaps: dict[str, sqlite3.Connection] = {}

    # -- records ---------------------------------------------------------
    def next_seq(self, kind: str) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM r WHERE kind = ?", (kind,)).fetchone()
        return int(row[0])

    def get(self, kind: str, id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT data FROM r WHERE kind = ? AND id = ?", (kind, id)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind: str, id: str, data: dict[str, Any]) -> None:
        blob = json.dumps(data, sort_keys=True)
        cur = self.conn.execute("UPDATE r SET data = ? WHERE kind = ? AND id = ?", (blob, kind, id))
        if cur.rowcount == 0:
            self.conn.execute(
                "INSERT INTO r (kind, id, seq, data) VALUES (?, ?, ?, ?)", (kind, id, self.next_seq(kind), blob)
            )

    def delete(self, kind: str, id: str) -> None:
        self.conn.execute("DELETE FROM r WHERE kind = ? AND id = ?", (kind, id))

    def all(self, kind: str) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT data FROM r WHERE kind = ? ORDER BY seq", (kind,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def dump(self) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for kind, data in self.conn.execute("SELECT kind, data FROM r ORDER BY kind, seq"):
            out.setdefault(kind, []).append(json.loads(data))
        return out

    # -- transactions and snapshots --------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.conn.execute("SAVEPOINT tx")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK TO tx")
            self.conn.execute("RELEASE tx")
            raise
        else:
            self.conn.execute("RELEASE tx")

    def snapshot(self, snapshot_id: str) -> str:
        copy = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.conn.backup(copy)
        self._snaps[snapshot_id] = copy
        return snapshot_id

    def restore(self, snapshot_id: str) -> None:
        if snapshot_id not in self._snaps:
            raise KeyError(f"Unknown snapshot {snapshot_id!r}")
        self._snaps[snapshot_id].backup(self.conn)

    def close(self) -> None:
        for c in self._snaps.values():
            c.close()
        self.conn.close()
