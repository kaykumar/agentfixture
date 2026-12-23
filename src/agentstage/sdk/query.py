"""A tiny query helper used for checks: ``refunds.where(amount__gt=300).count()``."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Iterator


def _num(a: Any, b: Any) -> Any:
    if isinstance(a, Decimal) and isinstance(b, (int, float, str)) and not isinstance(b, bool):
        try:
            return Decimal(str(b))
        except InvalidOperation:
            return b
    return b


def _cmp(fn: Callable[[Any, Any], bool]) -> Callable[[Any, Any], bool]:
    def op(a: Any, b: Any) -> bool:
        return a is not None and fn(a, _num(a, b))

    return op


_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": lambda a, b: a == _num(a, b),
    "ne": lambda a, b: a != _num(a, b),
    "gt": _cmp(lambda a, b: a > b),
    "gte": _cmp(lambda a, b: a >= b),
    "lt": _cmp(lambda a, b: a < b),
    "lte": _cmp(lambda a, b: a <= b),
    "in": lambda a, b: a in b,
    "contains": lambda a, b: a is not None and b in a,
    "icontains": lambda a, b: a is not None and str(b).lower() in str(a).lower(),
    "startswith": lambda a, b: a is not None and str(a).startswith(str(b)),
    "isnull": lambda a, b: (a is None) == bool(b),
}


def get_field(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def matches(item: Any, lookups: dict[str, Any]) -> bool:
    for key, expected in lookups.items():
        name, _, op = key.partition("__")
        op = op or "eq"
        if op not in _OPS:
            raise ValueError(f"Unknown lookup {op!r} in {key!r}. Use one of: {', '.join(_OPS)}")
        if not _OPS[op](get_field(item, name), expected):
            return False
    return True


class Query:
    """A filtered, ordered list of records (resources or actions)."""

    def __init__(self, items: Iterable[Any]):
        self._items = list(items)

    def where(self, predicate: Callable[[Any], bool] | None = None, **lookups: Any) -> "Query":
        return Query(i for i in self._items if (predicate is None or predicate(i)) and matches(i, lookups))

    def exclude(self, predicate: Callable[[Any], bool] | None = None, **lookups: Any) -> "Query":
        keep = set(map(id, self.where(predicate, **lookups)._items))
        return Query(i for i in self._items if id(i) not in keep)

    def count(self) -> int:
        return len(self._items)

    def exists(self) -> bool:
        return bool(self._items)

    def first(self) -> Any:
        return self._items[0] if self._items else None

    def last(self) -> Any:
        return self._items[-1] if self._items else None

    def all(self) -> list[Any]:
        return list(self._items)

    def values(self, name: str) -> list[Any]:
        return [get_field(i, name) for i in self._items]

    def sum(self, name: str) -> Any:
        vals = [v for v in self.values(name) if v is not None]
        return sum(vals, Decimal(0) if vals and isinstance(vals[0], Decimal) else 0)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    def __getitem__(self, i: int) -> Any:
        return self._items[i]

    def __repr__(self) -> str:
        return f"Query({len(self._items)} items)"
