"""A small, safe SOQL-like query language for the CRM component.

The supported subset::

    SELECT field[, field...] | COUNT() FROM Object
        [WHERE condition [AND condition...] | [OR condition...]]
        [ORDER BY field [ASC|DESC] [NULLS FIRST|LAST][, ...]]
        [LIMIT n] [OFFSET n]

A condition is ``field op value`` (``=``, ``!=``, ``<>``, ``<``, ``<=``, ``>``, ``>=``), ``field LIKE 'pat%'``,
``field [NOT] IN (v1, v2)``, ``NOT condition`` or a condition in parentheses. Values are quoted strings,
numbers, dates (``2026-03-31``), ``TRUE``, ``FALSE`` and ``NULL``. Mixing ``AND`` and ``OR`` needs parentheses.

The text is tokenized and parsed here, field names are checked against the object's fields, and the result
is compiled to SQL in which every value and field path is a bound parameter. Nothing the caller wrote is
pasted into the SQL. Anything outside the subset is refused with a ``ToolError`` (code ``invalid_query``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Union

from ..sdk import ToolError

MAX_QUERY_LENGTH = 4000
MAX_LIMIT = 2000
MAX_OFFSET = 2000
MAX_IN_VALUES = 200

SUBSET = "SELECT fields FROM Object [WHERE ...] [ORDER BY ...] [LIMIT n] [OFFSET n]"
UNSUPPORTED = {
    "GROUP": "GROUP BY", "HAVING": "HAVING", "WITH": "WITH", "FOR": "FOR VIEW/UPDATE/REFERENCE",
    "USING": "USING SCOPE", "TYPEOF": "TYPEOF", "INCLUDES": "INCLUDES", "EXCLUDES": "EXCLUDES",
    "UNION": "UNION", "JOIN": "JOIN", "INTO": "INTO",
}

_TOKEN = re.compile(
    r"""
    (?P<ws>\s+)
   |(?P<datetime>\d{4}-\d{2}-\d{2}T[\w:.+-]*)
   |(?P<date>\d{4}-\d{2}-\d{2}(?![\w:]))
   |(?P<num>-?\d+(?:\.\d+)?(?![\w.]))
   |(?P<name>[A-Za-z_][A-Za-z0-9_]*)
   |(?P<str>')
   |(?P<op><=|>=|!=|<>|=|<|>)
   |(?P<punct>[(),.*])
    """,
    re.X,
)
_ESCAPES = {"'": "'", '"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}


def _err(message: str) -> ToolError:
    return ToolError("invalid_query", message)


@dataclass
class Token:
    kind: str  # name | str | num | date | op | punct | end
    value: str
    pos: int

    def word(self) -> str:
        return self.value.upper() if self.kind == "name" else ""


def tokenize(text: str) -> list[Token]:
    if len(text) > MAX_QUERY_LENGTH:
        raise _err(f"The query is longer than {MAX_QUERY_LENGTH} characters.")
    out: list[Token] = []
    i = 0
    while i < len(text):
        m = _TOKEN.match(text, i)
        if m is None:
            raise _err(f"Unexpected character {text[i]!r} at position {i}. Supported: {SUBSET}.")
        kind = m.lastgroup or ""
        if kind == "ws":
            i = m.end()
            continue
        if kind == "datetime":
            raise _err(f"Datetime literals ({m.group()}) aren't supported; compare date fields with YYYY-MM-DD.")
        if kind == "str":
            value, i = _string(text, i)
            out.append(Token("str", value, m.start()))
            continue
        out.append(Token(kind, m.group(), m.start()))
        i = m.end()
    out.append(Token("end", "", len(text)))
    return out


def _string(text: str, start: int) -> tuple[str, int]:
    buf: list[str] = []
    i = start + 1
    while i < len(text):
        c = text[i]
        if c == "'":
            return "".join(buf), i + 1
        if c == "\\":
            if i + 1 >= len(text):
                break
            nxt = text[i + 1]
            if nxt in _ESCAPES:
                buf.append(_ESCAPES[nxt])
            elif nxt in "%_":
                buf.append("\\" + nxt)  # kept for LIKE, where it means a literal % or _
            else:
                raise _err(f"Unknown escape sequence \\{nxt} at position {i}.")
            i += 2
            continue
        buf.append(c)
        i += 1
    raise _err(f"Unterminated string starting at position {start}.")


# -- the syntax tree ------------------------------------------------------------------------------------


@dataclass
class Value:
    kind: str  # str | num | date | bool | null
    value: Any


@dataclass
class Cond:
    field: str
    op: str  # = != < <= > >= LIKE IN NOT IN
    value: Union[Value, list[Value]]


@dataclass
class Not:
    inner: "Expr"


@dataclass
class BoolOp:
    op: str  # AND | OR
    items: list["Expr"]


Expr = Union[Cond, Not, BoolOp]


@dataclass
class Order:
    field: str
    desc: bool = False
    nulls_first: bool | None = None


@dataclass
class Select:
    object: str
    fields: list[str] = field(default_factory=list)
    count: bool = False
    where: Expr | None = None
    order: list[Order] = field(default_factory=list)
    limit: int | None = None
    offset: int | None = None


# -- the parser ----------------------------------------------------------------------------------------


class _Parser:
    def __init__(self, text: str):
        self.toks = tokenize(text)
        self.i = 0

    @property
    def tok(self) -> Token:
        return self.toks[self.i]

    def next(self) -> Token:
        t = self.toks[self.i]
        self.i += 1
        return t

    def at_word(self, *words: str) -> bool:
        return self.tok.word() in words

    def at(self, kind: str, value: str | None = None) -> bool:
        return self.tok.kind == kind and (value is None or self.tok.value == value)

    def expect_word(self, word: str) -> None:
        if not self.at_word(word):
            raise self.unexpected(f"expected {word}")
        self.next()

    def expect(self, kind: str, value: str) -> None:
        if not self.at(kind, value):
            raise self.unexpected(f"expected {value!r}")
        self.next()

    def unexpected(self, what: str) -> ToolError:
        t = self.tok
        if t.kind == "end":
            return _err(f"The query ended early: {what}.")
        if t.word() in UNSUPPORTED:
            return _err(f"{UNSUPPORTED[t.word()]} isn't supported. Supported: {SUBSET}.")
        shown = f"'{t.value}'" if t.kind == "str" else t.value
        return _err(f"Unexpected {shown} at position {t.pos}: {what}.")

    # -- pieces --------------------------------------------------------------------------------------
    def field_name(self) -> str:
        t = self.tok
        if t.kind == "punct" and t.value == "*":
            raise _err("SELECT * isn't supported: list the fields you want (see describe_object).")
        if t.kind == "punct" and t.value == "(":
            raise _err("Subqueries aren't supported.")
        if t.kind != "name":
            raise self.unexpected("expected a field name")
        self.next()
        if self.at("punct", "."):
            raise _err(f"Relationship fields ({t.value}.…) aren't supported; query the related object separately.")
        if self.at("punct", "("):
            raise _err(f"Functions such as {t.value}() aren't supported (only COUNT() in the SELECT list).")
        return t.value

    def integer(self, clause: str, cap: int) -> int:
        t = self.tok
        if t.kind != "num" or not re.fullmatch(r"\d+", t.value):
            raise self.unexpected(f"{clause} needs a whole number")
        self.next()
        n = int(t.value)
        if n > cap:
            raise _err(f"{clause} can be at most {cap}.")
        return n

    def value(self) -> Value:
        t = self.tok
        if t.kind == "str":
            self.next()
            return Value("str", t.value)
        if t.kind == "num":
            self.next()
            return Value("num", float(t.value) if "." in t.value else int(t.value))
        if t.kind == "date":
            self.next()
            return Value("date", t.value)
        w = t.word()
        if w in ("TRUE", "FALSE"):
            self.next()
            return Value("bool", w == "TRUE")
        if w == "NULL":
            self.next()
            return Value("null", None)
        if t.kind == "name":
            raise _err(f"Unknown value {t.value} at position {t.pos}; quote strings like '{t.value}'.")
        raise self.unexpected("expected a value")

    # -- clauses -------------------------------------------------------------------------------------
    def select(self) -> Select:
        self.expect_word("SELECT")
        fields: list[str] = []
        count = False
        if self.at_word("COUNT") and self.toks[self.i + 1].kind == "punct" and self.toks[self.i + 1].value == "(":
            self.next()
            self.next()
            if self.at("name"):
                self.field_name()
            self.expect("punct", ")")
            count = True
        else:
            if self.at_word("FROM"):
                raise self.unexpected("expected a field name")
            fields.append(self.field_name())
            while self.at("punct", ","):
                self.next()
                fields.append(self.field_name())
        self.expect_word("FROM")
        if self.tok.kind != "name":
            raise self.unexpected("expected an object name")
        sel = Select(self.next().value, fields, count)
        if self.at("punct", ","):
            raise _err("Querying more than one object isn't supported.")
        if self.at_word("WHERE"):
            self.next()
            sel.where = self.expr()
        if self.at_word("ORDER"):
            self.next()
            self.expect_word("BY")
            sel.order = self.order_list()
        if self.at_word("LIMIT"):
            self.next()
            sel.limit = self.integer("LIMIT", MAX_LIMIT)
        if self.at_word("OFFSET"):
            self.next()
            sel.offset = self.integer("OFFSET", MAX_OFFSET)
        self.end()
        return sel

    def end(self) -> None:
        if not self.at("end"):
            raise self.unexpected("expected the end of the query")

    def order_list(self) -> list[Order]:
        out = [self.order()]
        while self.at("punct", ","):
            self.next()
            out.append(self.order())
        return out

    def order(self) -> Order:
        o = Order(self.field_name())
        if self.at_word("ASC", "DESC"):
            o.desc = self.next().word() == "DESC"
        if self.at_word("NULLS"):
            self.next()
            if not self.at_word("FIRST", "LAST"):
                raise self.unexpected("expected FIRST or LAST after NULLS")
            o.nulls_first = self.next().word() == "FIRST"
        return o

    def expr(self) -> Expr:
        items = [self.term()]
        op = ""
        while self.at_word("AND", "OR"):
            w = self.next().word()
            if op and w != op:
                raise _err("Mixing AND and OR needs parentheses, e.g. a = 1 AND (b = 2 OR c = 3).")
            op = w
            items.append(self.term())
        return items[0] if len(items) == 1 else BoolOp(op, items)

    def term(self) -> Expr:
        if self.at_word("NOT"):
            self.next()
            return Not(self.term())
        if self.at("punct", "("):
            self.next()
            if self.at_word("SELECT"):
                raise _err("Subqueries aren't supported.")
            inner = self.expr()
            self.expect("punct", ")")
            return inner
        return self.cond()

    def cond(self) -> Cond:
        if self.tok.kind != "name" and self.tok.kind != "punct":
            raise self.unexpected("expected a field name")
        name = self.field_name()
        if self.at("op"):
            op = self.next().value
            return Cond(name, "!=" if op == "<>" else op, self.value())
        if self.at_word("LIKE"):
            self.next()
            return Cond(name, "LIKE", self.value())
        negate = False
        if self.at_word("NOT"):
            self.next()
            negate = True
            if not self.at_word("IN"):
                raise self.unexpected("expected IN after NOT")
        if self.at_word("IN"):
            self.next()
            self.expect("punct", "(")
            if self.at_word("SELECT"):
                raise _err("Subqueries aren't supported.")
            values = [self.value()]
            while self.at("punct", ","):
                self.next()
                values.append(self.value())
            self.expect("punct", ")")
            if len(values) > MAX_IN_VALUES:
                raise _err(f"IN lists can have at most {MAX_IN_VALUES} values.")
            return Cond(name, "NOT IN" if negate else "IN", values)
        raise self.unexpected(f"expected an operator after {name}")


def parse_query(text: str) -> Select:
    """Parse a full query. Raises ``ToolError("invalid_query")`` for anything outside the subset."""
    return _Parser(text).select()


def parse_where(text: str) -> Expr:
    """Parse just a WHERE condition (without the word WHERE)."""
    p = _Parser(text)
    if p.at_word("WHERE"):
        p.next()
    e = p.expr()
    p.end()
    return e


def parse_order_by(text: str) -> list[Order]:
    """Parse just an ORDER BY list (without the words ORDER BY)."""
    p = _Parser(text)
    if p.at_word("ORDER"):
        p.next()
        p.expect_word("BY")
    out = p.order_list()
    p.end()
    return out


# -- compiling to parameterised SQL ----------------------------------------------------------------------


@dataclass
class ObjectInfo:
    """What the compiler needs to know about an object: its store kind and its fields' types.

    ``kinds`` maps each field to ``id``, ``string``, ``picklist``, ``number``, ``boolean`` or ``date``.
    ``resolve`` turns a field name as written (``StageName``, ``stage_name``) into the stored field name.
    """

    name: str
    table: str
    kinds: dict[str, str]
    resolve: Callable[[str], str]


_CASELESS = ("string", "picklist")


def _column(info: ObjectInfo, raw: str, params: list[Any]) -> tuple[str, str]:
    name = info.resolve(raw)
    kind = info.kinds[name]
    params.append(f"$.{name}")
    if kind == "number":
        return "CAST(json_extract(data, ?) AS REAL)", kind
    if kind in _CASELESS:
        return "json_extract(data, ?) COLLATE NOCASE", kind
    return "json_extract(data, ?)", kind


def _bind(info: ObjectInfo, raw: str, kind: str, v: Value) -> Any:
    ok = {
        "number": ("num",),
        "boolean": ("bool",),
        "date": ("date", "str"),
        "id": ("str",),
        "string": ("str",),
        "picklist": ("str",),
    }[kind]
    if v.kind not in ok:
        need = {"number": "a number", "boolean": "TRUE or FALSE", "date": "a date like 2026-03-31"}.get(kind, "a quoted string")
        raise _err(f"{raw} on {info.name} is a {kind} field; compare it with {need}.")
    if kind == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v.value)):
        raise _err(f"{raw} on {info.name} is a date field; use YYYY-MM-DD, not {v.value!r}.")
    if kind == "boolean":
        return 1 if v.value else 0
    return v.value


def _cond(info: ObjectInfo, c: Cond, params: list[Any]) -> str:
    if c.op in ("IN", "NOT IN"):
        assert isinstance(c.value, list)
        col_params: list[Any] = []
        col, kind = _column(info, c.field, col_params)
        if any(v.kind == "null" for v in c.value):
            raise _err("NULL can't be used inside IN (…); use field = NULL.")
        bound = [_bind(info, c.field, kind, v) for v in c.value]
        marks = ", ".join("?" for _ in bound)
        if c.op == "IN":
            params.extend([*col_params, *bound])
            return f"{col} IN ({marks})"
        params.extend([*col_params, *col_params, *bound])
        return f"({col} IS NULL OR {col} NOT IN ({marks}))"
    assert isinstance(c.value, Value)
    v = c.value
    col_params = []
    col, kind = _column(info, c.field, col_params)
    if v.kind == "null":
        if c.op not in ("=", "!="):
            raise _err(f"NULL can only be compared with = or != ({c.field} {c.op} NULL).")
        params.extend(col_params)
        return f"{col} IS {'NOT ' if c.op == '!=' else ''}NULL"
    if c.op == "LIKE":
        if kind not in ("string", "picklist", "id"):
            raise _err(f"LIKE only works on text fields; {c.field} on {info.name} is a {kind} field.")
        if v.kind != "str":
            raise _err(f"LIKE needs a quoted pattern, e.g. {c.field} LIKE 'Acme%'.")
        params.extend([*col_params, v.value])
        return f"{col} LIKE ? ESCAPE '\\'"
    bound = _bind(info, c.field, kind, v)
    if kind == "boolean" and c.op not in ("=", "!="):
        raise _err(f"{c.field} on {info.name} is a boolean field; use = or !=.")
    if c.op == "!=":
        # Like SOQL, "field != value" also matches records where the field is empty.
        params.extend([*col_params, *col_params, bound])
        return f"({col} IS NULL OR {col} != ?)"
    params.extend([*col_params, bound])
    return f"{col} {c.op} ?"


def compile_where(info: ObjectInfo, expr: Expr, params: list[Any]) -> str:
    """SQL for a condition; appends its bound values to ``params``."""
    if isinstance(expr, Cond):
        return _cond(info, expr, params)
    if isinstance(expr, Not):
        return f"NOT COALESCE(({compile_where(info, expr.inner, params)}), 0)"
    return "(" + f" {expr.op} ".join(compile_where(info, e, params) for e in expr.items) + ")"


def compile_order(info: ObjectInfo, orders: list[Order], params: list[Any]) -> str:
    """SQL for an ORDER BY list (nulls first when ascending, last when descending, as in SOQL)."""
    parts = []
    for o in orders:
        col_params: list[Any] = []
        col, _ = _column(info, o.field, col_params)
        nulls_first = (not o.desc) if o.nulls_first is None else o.nulls_first
        params.extend([*col_params, *col_params])
        parts.append(f"({col} IS NULL) {'DESC' if nulls_first else 'ASC'}, {col} {'DESC' if o.desc else 'ASC'}")
    return ", ".join(parts)


def compile_select(
    info: ObjectInfo,
    where: Expr | None = None,
    order: list[Order] | None = None,
    *,
    limit: int | None = None,
    offset: int | None = None,
    count: bool = False,
    table: str = "r",
) -> tuple[str, list[Any]]:
    """A full parameterised SQL statement over the SDK store table (``kind``, ``id``, ``seq``, ``data``)."""
    params: list[Any] = [info.table]
    sql = f"SELECT {'COUNT(*)' if count else 'data'} FROM {table} WHERE kind = ?"
    if where is not None:
        sql += f" AND {compile_where(info, where, params)}"
    if count:
        return sql, params
    order_sql = compile_order(info, order or [], params)
    sql += f" ORDER BY {order_sql + ', ' if order_sql else ''}seq LIMIT ? OFFSET ?"
    params.extend([MAX_LIMIT if limit is None else limit, offset or 0])
    return sql, params
