"""Bigtable for the Google Cloud adapter, on Google's Bigtable emulator (``cbtemulator``).

A mixin of ``GCP`` (see ``gcp.py``). The emulator only speaks gRPC, so the adapter calls it with the small
standard-library gRPC client in ``_grpc.py``: the admin API for tables and column families, the data API for
rows. Agent code reaches it through ``BIGTABLE_EMULATOR_HOST`` like any client library.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from ..sdk.component import State, ToolError, tool
from . import _grpc
from ._grpc import Msg, first, message, parse, signed

ADMIN = "/google.bigtable.admin.v2.BigtableTableAdmin/"
DATA = "/google.bigtable.v2.Bigtable/"
SCHEMA_VIEW = 2
_GRPC_TOOL_CODES = {3: "invalid_request", 5: "not_found", 6: "already_exists", 9: "precondition_failed",
                    7: "forbidden", 16: "unauthorized"}

Cells = dict[tuple[str, bytes], list[tuple[int, bytes]]]  # (family, qualifier) -> [(timestamp, value)], newest first


def _text(value: bytes) -> Any:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(value).decode()}


def _bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, Mapping) and "base64" in value:
        return base64.b64decode(value["base64"])
    return str(value).encode("utf-8")


def _column(name: str) -> tuple[str, bytes]:
    family, sep, qualifier = name.partition(":")
    if not sep or not family:
        raise ToolError("invalid_arguments", f"cell {name!r} must be named 'family:column'")
    return family, qualifier.encode("utf-8")


def _successor(prefix: bytes) -> bytes:
    """The first key after every key that starts with ``prefix`` (b"" if there is none)."""
    p = bytearray(prefix)
    while p and p[-1] == 0xFF:
        p.pop()
    if not p:
        return b""
    p[-1] += 1
    return bytes(p)


def set_cell(family: str, qualifier: bytes, value: bytes, timestamp: int = -1) -> Msg:
    """A SetCell mutation; timestamp -1 lets the server pick the time."""
    return message((1, message((1, family), (2, qualifier), (3, timestamp), (4, value))))


DELETE_ROW = message((4, Msg()))


def read_rows(responses: Sequence[bytes]) -> list[tuple[bytes, Cells]]:
    """Rows from ReadRows responses: chunks are joined into cells (split values too) and rows end at
    ``commit_row``; ``reset_row`` drops a row in progress, as the protocol says."""
    rows: list[tuple[bytes, Cells]] = []
    key: bytes = b""
    cells: Cells = {}
    family, qualifier, ts, value, partial = "", b"", 0, bytearray(), False
    for resp in responses:
        for raw in parse(resp).get(1, []):
            c = parse(raw)
            if first(c, 8):  # reset_row
                cells, value, partial = {}, bytearray(), False
                continue
            if set(c) <= {9}:  # only commit_row: the row's last cell came in an earlier chunk
                if first(c, 9):
                    rows.append((key, cells))
                    cells = {}
                continue
            if first(c, 1) is not None:
                key = first(c, 1)
            if first(c, 2) is not None:
                family = first(parse(first(c, 2)), 1, b"").decode("utf-8")
            if first(c, 3) is not None:
                qualifier = first(parse(first(c, 3)), 1, b"")
            if not partial:  # a new cell: an absent timestamp is 0 (proto3 leaves defaults out)
                ts = signed(first(c, 4, 0))
            value += first(c, 6, b"")
            partial = bool(first(c, 7, 0))  # value_size set means more of this value follows
            if not partial:
                cells.setdefault((family, qualifier), []).append((ts, bytes(value)))
                value = bytearray()
            if first(c, 9):  # commit_row
                rows.append((key, cells))
                cells = {}
    return rows


class BigtableMixin:
    """The Bigtable part of ``GCP``."""

    if TYPE_CHECKING:
        project: str
        bigtable_instance: str

        def url(self, service: str) -> str: ...

    # -- gRPC --------------------------------------------------------------
    @property
    def _bt_parent(self) -> str:
        return f"projects/{self.project}/instances/{self.bigtable_instance}"

    def _bt_table(self, name: str) -> str:
        if not name or "/" in name:
            raise ToolError("invalid_arguments", f"{name!r} isn't a table id")
        return f"{self._bt_parent}/tables/{name}"

    def _bt(self, method: str, request: bytes, what: str) -> list[bytes]:
        address = self.url("bigtable").split("://", 1)[-1]
        try:
            return _grpc.call(address, method, request)
        except _grpc.GrpcError as e:
            code = _GRPC_TOOL_CODES.get(e.code, "emulator_error")
            raise ToolError(code, f"{what}: {e.status}: {e.message}"[:400], status=e.code) from None

    def _bt_ready(self, b: Any) -> bool:
        try:
            _grpc.call(b.url.split("://", 1)[-1], ADMIN + "ListTables", message((1, self._bt_parent)), timeout=2)
            return True
        except Exception:  # not listening yet, or not speaking HTTP/2 yet
            return False

    def _bt_tables(self) -> list[str]:
        out: list[str] = []
        token = ""
        while True:
            r = parse(self._bt(ADMIN + "ListTables", message((1, self._bt_parent), (3, token)), "list tables")[0])
            out += [first(parse(t), 1, b"").decode().rsplit("/", 1)[-1] for t in r.get(1, [])]
            token = first(r, 2, b"").decode()
            if not token:
                return sorted(out)

    def _bt_families(self, table: str) -> list[str]:
        r = parse(self._bt(ADMIN + "GetTable", message((1, self._bt_table(table)), (2, SCHEMA_VIEW)),
                           f"read table {table}")[0])
        return sorted(first(parse(e), 1, b"").decode() for e in r.get(3, []))

    def _bt_create_table(self, name: str, families: Sequence[str]) -> None:
        fams = [message((1, f), (2, Msg())) for f in dict.fromkeys(families)]
        self._bt(ADMIN + "CreateTable", message((1, self._bt_parent), (2, name), (3, message((3, fams)))),
                 f"create table {name}")

    def _bt_delete_table(self, name: str) -> None:
        self._bt(ADMIN + "DeleteTable", message((1, self._bt_table(name))), f"delete table {name}")

    def _bt_add_families(self, table: str, families: Sequence[str]) -> None:
        mods = [message((1, f), (2, Msg())) for f in families]
        if mods:
            self._bt(ADMIN + "ModifyColumnFamilies", message((1, self._bt_table(table)), (2, mods)),
                     f"add column families to {table}")

    def _bt_mutate(self, table: str, row_key: bytes, mutations: Sequence[Msg]) -> None:
        self._bt(DATA + "MutateRow", message((1, self._bt_table(table)), (2, row_key), (3, list(mutations))),
                 f"write to {table}")

    def _bt_read(self, table: str, keys: Sequence[bytes] = (), prefix: bytes = b"", limit: int = 0,
                 latest: bool = True) -> list[tuple[bytes, Cells]]:
        rowset = None
        if keys:
            rowset = message((1, list(keys)))
        elif prefix:
            rowset = message((2, message((1, prefix), (3, _successor(prefix)))))
        flt = message((12, 1)) if latest else None  # cells_per_column_limit_filter: the newest version only
        req = message((1, self._bt_table(table)), (2, rowset), (3, flt), (4, limit))
        return read_rows(self._bt(DATA + "ReadRows", req, f"read {table}"))

    @staticmethod
    def _bt_row(table: str, key: bytes, cells: Cells) -> dict[str, Any]:
        return {"table": table, "row_key": _text(key),
                "cells": {f"{f}:{q.decode('utf-8', 'replace')}": _text(v[0][1]) for (f, q), v in sorted(cells.items())}}

    # -- inventory, seed, snapshots -----------------------------------------
    def _bt_inventory(self) -> dict[str, list[dict[str, Any]]]:
        tables = self._bt_tables()
        return {"bigtable_tables": [{"name": t, "column_families": self._bt_families(t)} for t in tables],
                "bigtable_rows": [self._bt_row(t, k, c) for t in tables for k, c in self._bt_read(t)]}

    def _bt_seed(self, seed: Mapping[str, Any]) -> None:
        for table, spec in seed.items():
            spec = spec or {}
            rows = spec.get("rows") or {}
            families = list(spec.get("column_families") or [])
            families += [f for cells in rows.values() for f, _ in map(_column, cells) if f not in families]
            self._bt_create_table(table, families)
            for key, cells in rows.items():
                self._bt_mutate(table, _bytes(key), [set_cell(*_column(c), _bytes(v)) for c, v in cells.items()])

    def _bt_capture(self) -> dict[str, Any]:
        return {t: {"families": self._bt_families(t), "rows": dict(self._bt_read(t, latest=False))}
                for t in self._bt_tables()}

    def _bt_restore(self, snap: Mapping[str, Any]) -> None:
        have = set(self._bt_tables())
        for t in have - set(snap):
            self._bt_delete_table(t)
        for t, spec in snap.items():
            if t in have and self._bt_families(t) != spec["families"]:
                self._bt_delete_table(t)  # column families changed: start the table again
                have.discard(t)
            if t not in have:
                self._bt_create_table(t, spec["families"])
            elif dict(self._bt_read(t, latest=False)) == spec["rows"]:
                continue
            else:
                self._bt(ADMIN + "DropRowRange", message((1, self._bt_table(t)), (3, True)), f"clear {t}")
            for key, cells in spec["rows"].items():
                muts = [set_cell(f, q, v, ts) for (f, q), versions in cells.items() for ts, v in reversed(versions)]
                self._bt_mutate(t, key, muts)

    # -- tools ---------------------------------------------------------------
    @tool
    def bigtable_list_tables(self, s: State) -> list[dict[str, Any]]:
        """List Bigtable tables and their column families."""
        return [{"name": t, "column_families": self._bt_families(t)} for t in self._bt_tables()]

    @tool(mutating=True)
    def bigtable_create_table(self, s: State, name: str, column_families: list[str]) -> dict[str, Any]:
        """Create a table with the given column families."""
        self._bt_create_table(name, column_families)
        return {"name": name, "column_families": sorted(set(column_families))}

    @tool(mutating=True, risk="data")
    def bigtable_delete_table(self, s: State, name: str) -> dict[str, Any]:
        """Delete a table and all its rows."""
        self._bt_delete_table(name)
        return {"deleted": name}

    @tool(mutating=True)
    def bigtable_write_row(self, s: State, table: str, row_key: str, cells: dict[str, str]) -> dict[str, Any]:
        """Write cells to a row, e.g. {"profile:name": "Ada"}. Missing column families are added to the table."""
        cols = [_column(c) for c in cells]
        missing = [f for f in dict.fromkeys(f for f, _ in cols) if f not in self._bt_families(table)]
        self._bt_add_families(table, missing)
        self._bt_mutate(table, row_key.encode("utf-8"),
                        [set_cell(f, q, _bytes(v)) for (f, q), v in zip(cols, cells.values(), strict=True)])
        return {"table": table, "row_key": row_key, "cells": dict(cells)}

    @tool
    def bigtable_read_row(self, s: State, table: str, row_key: str) -> dict[str, Any]:
        """Read one row: the newest value of each cell."""
        rows = self._bt_read(table, keys=[row_key.encode("utf-8")])
        if not rows:
            raise ToolError("not_found", f"No row {row_key!r} in {table}", status=404)
        return self._bt_row(table, *rows[0])

    @tool
    def bigtable_read_rows(self, s: State, table: str, prefix: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """Read rows in key order, optionally only keys starting with prefix."""
        rows = self._bt_read(table, prefix=prefix.encode("utf-8"), limit=max(1, min(limit, 1000)))
        return [self._bt_row(table, k, c) for k, c in rows]

    @tool(mutating=True, risk="data")
    def bigtable_delete_row(self, s: State, table: str, row_key: str) -> dict[str, Any]:
        """Delete a row and all its cells."""
        self._bt_mutate(table, row_key.encode("utf-8"), [DELETE_ROW])
        return {"deleted": {"table": table, "row_key": row_key}}


__all__ = ["BigtableMixin", "read_rows", "set_cell"]
