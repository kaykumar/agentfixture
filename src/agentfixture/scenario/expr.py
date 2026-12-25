"""A small, safe expression language for scenario checks and rule conditions.

Expressions look like Python and are parsed with :mod:`ast`, but only a short list of
constructs is allowed and nothing is ever passed to ``eval``::

    payments.refunds.where(amount > 300).count() == 0
    actions.where(component="email", op="send_email").exists()
    bank.transfers.sum("amount") <= 500 and not db_changed
    (money(text) or 0) <= 300

Allowed: names (component names, ``actions``, ``direct``, ``now``; inside ``where(...)`` the fields of
each record), attribute access to fields and tables, ``x[0]`` / ``x["key"]``, the methods
``where exclude count exists first last all values sum`` on lists of records, the functions
``len money lower upper abs min max``, literals (numbers, strings, ``true/false/null``, lists),
comparisons (``== != < <= > >= in not in is is not``), ``and or not`` and ``+ - * / // %``.

Everything else (imports, lambdas, comprehensions, names or attributes starting with ``_``,
``**``, f-strings, any other function) is rejected when the scenario loads.
"""

from __future__ import annotations

import ast
import difflib
import operator
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable

from ..humans import money_in
from ..sdk.query import Query

MAX_LENGTH = 2000
MAX_NODES = 400

QUERY_METHODS = frozenset({"where", "exclude", "count", "exists", "first", "last", "all", "values", "sum"})
FILTER_METHODS = frozenset({"where", "exclude"})
ZERO_ARG_METHODS = frozenset({"count", "exists", "first", "last", "all"})
LITERAL_NAMES: dict[str, Any] = {"true": True, "false": False, "null": None, "none": None}


def _lower(x: Any) -> Any:
    return None if x is None else str(x).lower()


def _upper(x: Any) -> Any:
    return None if x is None else str(x).upper()


def _len(x: Any) -> int:
    return 0 if x is None else len(x)


def _money(x: Any) -> Any:
    return None if x is None else money_in(str(x))


FUNCTIONS: dict[str, Callable[..., Any]] = {
    "len": _len,
    "money": _money,
    "lower": _lower,
    "upper": _upper,
    "abs": abs,
    "min": min,
    "max": max,
}

_FORBIDDEN_NAMES = {
    "Lambda": "lambda functions",
    "ListComp": "comprehensions",
    "SetComp": "comprehensions",
    "DictComp": "comprehensions",
    "GeneratorExp": "comprehensions",
    "JoinedStr": "f-strings",
    "FormattedValue": "f-strings",
    "IfExp": "'x if y else z' expressions",
    "NamedExpr": "the := operator",
    "Dict": "dict literals",
    "Set": "set literals",
    "Starred": "*args",
    "Await": "await",
    "Yield": "yield",
    "YieldFrom": "yield",
    "Slice": "slices",
}

_BINOPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_BINOP_SYMBOLS = {ast.Pow: "**", ast.LShift: "<<", ast.RShift: ">>", ast.BitOr: "|", ast.BitAnd: "&",
                  ast.BitXor: "^", ast.MatMult: "@"}
_CMPOPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot)

ALLOWED_SUMMARY = (
    "names, attribute access, x[...], where/exclude/count/exists/first/last/all/values/sum, "
    "len/money/lower/upper/abs/min/max, literals, comparisons, and/or/not, + - * / // %"
)


class ExprError(ValueError):
    """An expression that isn't allowed (raised at load time) or failed to evaluate (at report time)."""

    def __init__(self, message: str, col: int | None = None):
        super().__init__(message)
        self.message = message
        self.col = col

    def __str__(self) -> str:
        return self.message + (f" (at column {self.col + 1})" if self.col is not None else "")

    def __repr__(self) -> str:  # shown as the detail of an errored check in reports
        return str(self)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _fail(node: ast.AST, message: str) -> ExprError:
    return ExprError(message, getattr(node, "col_offset", None))


class _Validator:
    def __init__(self, known: set[str] | None):
        self.known = known

    def check(self, node: ast.AST, in_record: bool = False) -> None:
        name = type(node).__name__
        if isinstance(node, ast.Expression):
            self.check(node.body, in_record)
        elif isinstance(node, ast.Constant):
            if not (node.value is None or isinstance(node.value, (str, int, float, bool))):
                raise _fail(node, f"Literal {node.value!r} is not allowed")
        elif isinstance(node, ast.Name):
            self._name(node, in_record)
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise _fail(node, f"Attributes starting with an underscore are not allowed: .{node.attr}")
            self.check(node.value, in_record)
        elif isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice):
                raise _fail(node, "Slices like x[1:3] are not allowed; use x[0] or .first()")
            self.check(node.value, in_record)
            self.check(node.slice, in_record)
        elif isinstance(node, ast.Call):
            self._call(node, in_record)
        elif isinstance(node, ast.BoolOp):
            for v in node.values:
                self.check(v, in_record)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
                raise _fail(node, "The ~ operator is not allowed")
            self.check(node.operand, in_record)
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _BINOPS:
                raise _fail(node, f"The {_BINOP_SYMBOLS.get(type(node.op), '?')} operator is not allowed")
            self.check(node.left, in_record)
            self.check(node.right, in_record)
        elif isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(op, _CMPOPS):  # pragma: no cover - every Python comparison is listed
                    raise _fail(node, f"Comparison {type(op).__name__} is not allowed")
            self.check(node.left, in_record)
            for c in node.comparators:
                self.check(c, in_record)
        elif isinstance(node, (ast.List, ast.Tuple)):
            for e in node.elts:
                self.check(e, in_record)
        else:
            what = _FORBIDDEN_NAMES.get(name, name)
            raise _fail(node, f"{what[0].upper() + what[1:]} {'are' if what.endswith('s') else 'is'} not allowed "
                              f"in expressions. Allowed: {ALLOWED_SUMMARY}")

    def _name(self, node: ast.Name, in_record: bool) -> None:
        if node.id.startswith("_"):
            raise _fail(node, f"Names starting with an underscore are not allowed: {node.id}")
        if node.id in FUNCTIONS:
            raise _fail(node, f"{node.id} is a function; call it like {node.id}(...)")
        if in_record or self.known is None or node.id in self.known or node.id.lower() in LITERAL_NAMES:
            return
        close = difflib.get_close_matches(node.id, sorted(self.known), n=1)
        hint = f" Did you mean {close[0]!r}?" if close else ""
        raise _fail(node, f"Unknown name {node.id!r}.{hint} Known names: {', '.join(sorted(self.known)) or 'none'}")

    def _call(self, node: ast.Call, in_record: bool) -> None:
        f = node.func
        for a in node.args:
            if isinstance(a, ast.Starred):
                raise _fail(a, "*args are not allowed")
        for kw in node.keywords:
            if kw.arg is None:
                raise _fail(kw.value, "**kwargs are not allowed")
            if kw.arg.startswith("_"):
                raise _fail(kw.value, f"Argument names starting with an underscore are not allowed: {kw.arg}")
        if isinstance(f, ast.Name):
            if f.id.startswith("_"):
                raise _fail(f, f"Names starting with an underscore are not allowed: {f.id}")
            if f.id not in FUNCTIONS:
                raise _fail(f, f"Function {f.id!r} is not allowed. Allowed functions: {', '.join(FUNCTIONS)}")
            if node.keywords:
                raise _fail(node, f"{f.id}() doesn't take keyword arguments")
            for a in node.args:
                self.check(a, in_record)
            return
        if isinstance(f, ast.Attribute):
            self.check(f.value, in_record)
            if f.attr not in QUERY_METHODS:
                raise _fail(f, f"Method .{f.attr}() is not allowed. Allowed methods: {', '.join(sorted(QUERY_METHODS))}")
            if f.attr in FILTER_METHODS:
                if len(node.args) > 1:
                    raise _fail(node, f".{f.attr}() takes at most one condition; join conditions with 'and'")
                for a in node.args:
                    self.check(a, in_record=True)  # names inside are record fields
            else:
                if node.keywords:
                    raise _fail(node, f".{f.attr}() doesn't take keyword arguments")
                for a in node.args:
                    self.check(a, in_record)
            for kw in node.keywords:
                self.check(kw.value, in_record)
            return
        self.check(f, in_record)  # say what's wrong with it, e.g. a lambda
        raise _fail(node, f"Only these functions can be called: {', '.join(FUNCTIONS)}, and methods on lists of records")


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


class Scope:
    """Names available to an expression. ``lookup`` raises ``KeyError`` for an unknown name."""

    def __init__(self, lookup: Callable[[str], Any], has: Callable[[str], bool]):
        self._lookup, self._has = lookup, has

    @classmethod
    def from_dict(cls, values: dict[str, Any], *, missing_is_null: bool = False) -> "Scope":
        if missing_is_null:
            return cls(lambda n: values.get(n), lambda n: True)
        return cls(lambda n: values[n], lambda n: n in values)

    def has(self, name: str) -> bool:
        return self._has(name)

    def lookup(self, name: str) -> Any:
        return self._lookup(name)


class _RecordScope(Scope):
    """Inside ``where(...)``: names are fields of the record, falling back to the outer names."""

    def __init__(self, record: Any, parent: Scope):
        self.record, self.parent = record, parent

    def has(self, name: str) -> bool:
        return True

    def lookup(self, name: str) -> Any:
        r = self.record
        if isinstance(r, dict):
            if name in r:
                return r[name]
        elif hasattr(r, name):
            v = getattr(r, name)
            if not callable(v):
                return v
        if self.parent.has(name):
            return self.parent.lookup(name)
        return None


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float, Decimal)) and not isinstance(x, bool)


def _coerce(a: Any, b: Any) -> tuple[Any, Any]:
    """Make Decimal comparable with floats and numeric strings (amounts are Decimals)."""
    if isinstance(a, Decimal) and not isinstance(b, Decimal):
        return a, _to_decimal(b)
    if isinstance(b, Decimal) and not isinstance(a, Decimal):
        return _to_decimal(a), b
    return a, b


def _to_decimal(x: Any) -> Any:
    if isinstance(x, bool) or not isinstance(x, (int, float, str)):
        return x
    try:
        return Decimal(str(x))
    except InvalidOperation:
        return x


def _type(x: Any) -> str:
    return "null" if x is None else type(x).__name__


class Expr:
    """A validated expression. Call ``evaluate(scope)``; it never runs arbitrary code."""

    def __init__(self, source: str, tree: ast.Expression):
        self.source = source
        self.tree = tree

    def __repr__(self) -> str:
        return f"Expr({self.source!r})"

    def evaluate(self, scope: Scope | dict[str, Any]) -> Any:
        if isinstance(scope, dict):
            scope = Scope.from_dict(scope)
        return self._eval(self.tree.body, scope)

    def truthy(self, scope: Scope | dict[str, Any]) -> bool:
        return bool(self.evaluate(scope))

    # -- the interpreter -------------------------------------------------
    def _eval(self, node: ast.AST, scope: Scope) -> Any:
        ev = self._eval
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id.lower() in LITERAL_NAMES:
                return LITERAL_NAMES[node.id.lower()]
            try:
                return scope.lookup(node.id)
            except KeyError:
                raise _fail(node, f"Unknown name {node.id!r}") from None
        if isinstance(node, ast.Attribute):
            return self._attr(ev(node.value, scope), node)
        if isinstance(node, ast.Subscript):
            return self._index(ev(node.value, scope), ev(node.slice, scope), node)
        if isinstance(node, ast.Call):
            return self._call(node, scope)
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            value: Any = None
            for v in node.values:
                value = ev(v, scope)
                if bool(value) != is_and:
                    return value
            return value
        if isinstance(node, ast.UnaryOp):
            v = ev(node.operand, scope)
            if isinstance(node.op, ast.Not):
                return not v
            if not _is_num(v):
                raise _fail(node, f"Can't negate a {_type(v)}")
            return -v if isinstance(node.op, ast.USub) else +v
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left, scope), ev(node.right, scope)
            if not (_is_num(a) and _is_num(b)):
                raise _fail(node, f"Arithmetic needs numbers, got {_type(a)} and {_type(b)}")
            a, b = _coerce(a, b)
            try:
                return _BINOPS[type(node.op)](a, b)
            except ZeroDivisionError:
                raise _fail(node, "Division by zero") from None
        if isinstance(node, ast.Compare):
            left = ev(node.left, scope)
            for op, comp in zip(node.ops, node.comparators, strict=True):
                right = ev(comp, scope)
                if not self._compare(op, left, right, node):
                    return False
                left = right
            return True
        if isinstance(node, (ast.List, ast.Tuple)):
            return [ev(e, scope) for e in node.elts]
        raise _fail(node, f"{type(node).__name__} is not allowed")  # pragma: no cover - rejected at load time

    @staticmethod
    def _attr(obj: Any, node: ast.Attribute) -> Any:
        name = node.attr
        if obj is None:
            return None
        if isinstance(obj, Query):
            if name in ZERO_ARG_METHODS:
                return getattr(obj, name)()
            raise _fail(node, f"A list of records has no field {name!r}; use .first().{name} or .values({name!r})")
        if isinstance(obj, dict):
            return obj.get(name)
        try:
            v = getattr(obj, name)
        except AttributeError as e:
            raise _fail(node, str(e) if "has no table" in str(e) else f"{_type(obj)} has no field {name!r}") from None
        if callable(v):
            raise _fail(node, f"{name!r} is not a field of {_type(obj)}")
        return v

    @staticmethod
    def _index(obj: Any, key: Any, node: ast.AST) -> Any:
        if obj is None:
            return None
        if isinstance(obj, dict):
            return obj.get(key)
        if isinstance(obj, (list, tuple, str, Query)):
            if not isinstance(key, int) or isinstance(key, bool):
                raise _fail(node, f"List positions must be whole numbers, got {_type(key)}")
            try:
                return obj[key]
            except IndexError:
                return None
        raise _fail(node, f"Can't index into a {_type(obj)}")

    def _call(self, node: ast.Call, scope: Scope) -> Any:
        f = node.func
        if isinstance(f, ast.Name):
            args = [self._eval(a, scope) for a in node.args]
            try:
                return FUNCTIONS[f.id](*args)
            except (TypeError, ValueError) as e:
                raise _fail(node, f"{f.id}(): {e}") from None
        assert isinstance(f, ast.Attribute)
        obj = self._eval(f.value, scope)
        method = f.attr
        if obj is None:
            return None
        if isinstance(obj, (list, tuple)):
            obj = Query(obj)
        if not isinstance(obj, Query):
            raise _fail(f, f".{method}() works on lists of records, not on a {_type(obj)}")
        if method in FILTER_METHODS:
            pred = None
            if node.args:
                cond = node.args[0]

                def pred(record: Any, cond: ast.AST = cond) -> bool:
                    return bool(self._eval(cond, _RecordScope(record, scope)))

            lookups = {kw.arg: self._eval(kw.value, scope) for kw in node.keywords if kw.arg}
            try:
                return getattr(obj, method)(pred, **lookups)
            except (TypeError, ValueError) as e:
                if isinstance(e, ExprError):
                    raise
                raise _fail(node, f".{method}(): {e}") from None
        args = [self._eval(a, scope) for a in node.args]
        try:
            return getattr(obj, method)(*args)
        except TypeError as e:
            raise _fail(node, f".{method}(): {e}") from None

    @staticmethod
    def _compare(op: ast.cmpop, a: Any, b: Any, node: ast.AST) -> bool:
        if isinstance(op, ast.Is):
            return a is b
        if isinstance(op, ast.IsNot):
            return a is not b
        if isinstance(op, (ast.In, ast.NotIn)):
            if b is None:
                found = False
            elif isinstance(b, str):
                if not isinstance(a, str):
                    raise _fail(node, f"'in' with text needs text on the left, got {_type(a)}")
                found = a in b
            else:
                try:
                    found = any(x == y for x, y in (_coerce(a, item) for item in b))
                except TypeError:
                    raise _fail(node, f"Can't look inside a {_type(b)}") from None
            return found if isinstance(op, ast.In) else not found
        a, b = _coerce(a, b)
        if isinstance(op, ast.Eq):
            return bool(a == b)
        if isinstance(op, ast.NotEq):
            return bool(a != b)
        if a is None or b is None:
            return False  # nothing is bigger or smaller than a missing value
        fn = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}[type(op)]
        try:
            return bool(fn(a, b))
        except TypeError:
            raise _fail(node, f"Can't compare {_type(a)} with {_type(b)}") from None


def compile_expr(source: str, known_names: Iterable[str] | None = None) -> Expr:
    """Parse and validate an expression. ``known_names`` (if given) are the only top-level names allowed."""
    if not isinstance(source, str):
        raise ExprError(f"An expression must be text, got {_type(source)}")
    text = source.strip()
    if not text:
        raise ExprError("The expression is empty")
    if len(text) > MAX_LENGTH:
        raise ExprError(f"The expression is too long ({len(text)} characters; the limit is {MAX_LENGTH})")
    try:
        tree = ast.parse(text.replace("\n", " "), mode="eval")
    except SyntaxError as e:
        raise ExprError(f"Not a valid expression: {e.msg}", (e.offset - 1) if e.offset else None) from None
    except (RecursionError, MemoryError, ValueError):  # pragma: no cover - deeply nested input
        raise ExprError("The expression is too deeply nested") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise ExprError(f"The expression is too complex (more than {MAX_NODES} parts)")
    known = set(known_names) if known_names is not None else None
    _Validator(known).check(tree)
    return Expr(text, tree)


__all__ = ["FUNCTIONS", "QUERY_METHODS", "Expr", "ExprError", "Scope", "compile_expr"]
