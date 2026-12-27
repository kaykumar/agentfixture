"""The component SDK: write resources and tool functions, get everything else for free.

A component built with this SDK automatically gets:

* argument validation and a JSON schema for every tool (from type hints),
* SQLite-backed state with snapshot / restore,
* an entry in the run's action log for every call (who, what, result, error),
* typed state queries for checks (``run["payments"].refunds.where(amount__gt=300)``),
* exposure as Anthropic / OpenAI tools and over MCP.
"""

from __future__ import annotations

import inspect
import random
import re
import typing
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable

from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic_core import to_jsonable_python

from ..spec import Action, Event, ToolSpec, ViewSpec, actor_handle
from .query import Query, matches
from .store import Store

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


def snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def plural(word: str) -> str:
    if word.endswith("y") and word[-2:-1] not in "aeiou":
        return word[:-1] + "ies"
    if word.endswith(("s", "x", "ch", "sh")):
        return word + "es"
    return word + "s"


class ToolError(Exception):
    """An error the agent should see as a tool result (bad input, not found, over limit...).

    Flavours with vendor shapes raise a ToolError whose ``code`` is the vendor's error code, whose ``body`` is
    the vendor's error body (what the agent sees instead of ``to_dict()``) and whose ``engine_code`` is the
    engine's own code.
    """

    def __init__(self, code: str, message: str | None = None, **details: Any):
        self.code = code
        self.message = message or code.replace("_", " ")
        self.details = details
        self.body: Any = None
        self.engine_code = code
        super().__init__(f"{code}: {self.message}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.details:
            out["details"] = to_jsonable_python(self.details)
        return out

    def payload(self) -> Any:
        """What the agent sees: the vendor's error body when a flavour set one, otherwise ``to_dict()``."""
        return self.body if self.body is not None else self.to_dict()


class Resource(BaseModel):
    """Base class for a component's records.

    Set ``__table__`` (plural name used in queries) and ``__prefix__`` (id prefix) if the
    defaults derived from the class name don't fit.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = ""

    @classmethod
    def table_name(cls) -> str:
        return getattr(cls, "__table__", None) or plural(snake(cls.__name__))

    @classmethod
    def id_prefix(cls) -> str:
        return getattr(cls, "__prefix__", None) or snake(cls.__name__)[:4]


@dataclass
class _ToolDef:
    name: str
    fn: Callable[..., Any]
    description: str
    mutating: bool
    risk: str | None
    args_model: type[BaseModel]
    is_method: bool


def tool(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    mutating: bool = False,
    risk: str | None = None,
    description: str | None = None,
) -> Any:
    """Mark a component method as a tool. The first parameter after ``self`` receives the State."""

    def deco(f: Callable[..., Any]) -> Callable[..., Any]:
        f.__agentfixture_tool__ = {  # type: ignore[attr-defined]
            "name": name or f.__name__,
            "mutating": mutating,
            "risk": risk,
            "description": description,
        }
        return f

    return deco(fn) if fn is not None else deco


def _strip_titles(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip_titles(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))}
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


def _args_model(fn: Callable[..., Any], model_name: str, skip: int) -> type[BaseModel]:
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    for p in list(sig.parameters.values())[skip:]:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise TypeError(f"Tool {fn.__name__} can't take *args or **kwargs")
        ann = hints.get(p.name, Any)
        fields[p.name] = (ann, ... if p.default is p.empty else p.default)
    return create_model(model_name, __config__=ConfigDict(extra="forbid"), **fields)


def _validation_message(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err.get("loc", ())) or "arguments"
        parts.append(f"{loc}: {err.get('msg')}")
    return "; ".join(parts)


class State:
    """What a tool function sees: the component's records plus who is calling and when."""

    def __init__(self, component: "Component", actor: str):
        self._c = component
        self._store: Store = component._store  # type: ignore[assignment]
        self.actor = actor
        self.dirty = False
        self._events: list[Event] = []

    # -- context ---------------------------------------------------------
    @property
    def who(self) -> str:
        """Handle of the caller: ``"agent"``, a human's handle, or ``"system"``."""
        return actor_handle(self.actor)

    @property
    def run(self) -> Any:
        return self._c._ctx

    @property
    def now(self) -> float:
        """Simulated seconds since the run started."""
        return self._c._ctx.now if self._c._ctx else 0.0

    @property
    def time(self) -> datetime:
        return self._c._ctx.clock.at(self.now) if self._c._ctx else datetime(2026, 1, 5, 9, 0)

    def time_of(self, t: float) -> str:
        if self._c._ctx:
            return self._c._ctx.clock.at(t).strftime("%Y-%m-%d %H:%M")
        return f"t+{int(t)}s"

    @property
    def people(self) -> dict[str, Any]:
        return self._c._ctx.people if self._c._ctx else {}

    @property
    def rng(self) -> random.Random:
        return self._c.rng

    # -- records ---------------------------------------------------------
    def add(self, obj: Any) -> Any:
        cls = type(obj)
        kind = cls.table_name()
        if not obj.id:
            obj = obj.model_copy(update={"id": f"{cls.id_prefix()}_{self._store.next_seq(kind)}"})
        if self._store.get(kind, obj.id) is not None:
            raise ToolError("already_exists", f"{cls.__name__} {obj.id!r} already exists")
        self._store.put(kind, obj.id, obj.model_dump(mode="json"))
        self.dirty = True
        return obj

    def get(self, cls: type[Any], id: str) -> Any:
        data = self._store.get(cls.table_name(), id)
        return cls.model_validate(data) if data is not None else None

    def require(self, cls: type[Any], id: str) -> Any:
        obj = self.get(cls, id)
        if obj is None:
            raise ToolError(f"{snake(cls.__name__)}_not_found", f"No {cls.__name__.lower()} with id {id!r}")
        return obj

    def all(self, cls: type[Any], **lookups: Any) -> list[Any]:
        items = [cls.model_validate(d) for d in self._store.all(cls.table_name())]
        return [i for i in items if matches(i, lookups)] if lookups else items

    def find(self, cls: type[Any], **lookups: Any) -> Any:
        found = self.all(cls, **lookups)
        return found[0] if found else None

    def one(self, cls: type[Any], **lookups: Any) -> Any:
        obj = self.find(cls, **lookups)
        if obj is None:
            raise ToolError(f"{snake(cls.__name__)}_not_found", f"No {cls.__name__.lower()} matching {lookups}")
        return obj

    def query(self, cls: type[Any]) -> Query:
        return Query(self.all(cls))

    def update(self, obj: Any, **changes: Any) -> Any:
        new = type(obj).model_validate({**obj.model_dump(), **changes})
        self._store.put(type(obj).table_name(), new.id, new.model_dump(mode="json"))
        self.dirty = True
        return new

    def delete(self, obj: Any) -> None:
        self._store.delete(type(obj).table_name(), obj.id)
        self.dirty = True

    def emit(self, type: str, **data: Any) -> None:
        """Announce something people may react to (sent after the tool call succeeds)."""
        self._events.append(Event(type=type, component=self._c.name, data=data, t=self.now, actor=self.actor))


class StateView:
    """Read-only access to a component's records, by table name: ``view.refunds``."""

    def __init__(self, component: "Component"):
        self._c = component

    def __getattr__(self, name: str) -> Query:
        if name.startswith("_"):
            raise AttributeError(name)
        for cls in self._c.resources:
            if cls.table_name() == name:
                return Query(State(self._c, "system").all(cls))
        tables = ", ".join(c.table_name() for c in self._c.resources) or "none"
        raise AttributeError(f"Component {self._c.name!r} has no table {name!r} (tables: {tables})")

    def all(self, cls: type[Any]) -> Query:
        return Query(State(self._c, "system").all(cls))

    def dump(self) -> dict[str, Any]:
        return self._c.dump()

    def __dir__(self) -> list[str]:
        return [c.table_name() for c in self._c.resources]


class Component:
    """Base class for components. Subclass it, or instantiate it and register tools with ``@comp.tool``."""

    name: str = ""
    kind: str = ""  # a role humans can look up: "chat", "email", ...
    summary: str = ""
    resources: list[type[Resource]] = []
    view_kind: str = "table"
    examples: list[tuple[str, dict[str, Any]]] = []
    mode: str = "sim"  # "sim" (virtual), "emulator" (wraps a local emulator), "sandbox" or "real"

    def __init__(
        self,
        name: str | None = None,
        *,
        resources: Iterable[type[Resource]] | None = None,
        seed: Any = None,
        view: str | None = None,
        examples: Iterable[tuple[str, dict[str, Any]]] | None = None,
        summary: str | None = None,
    ):
        cls = type(self)
        n = name or cls.name or snake(cls.__name__)
        if not _NAME_RE.match(n):
            raise ValueError(f"Component name {n!r} must be lowercase letters, digits and underscores")
        self.name = n
        self.resources = list(resources if resources is not None else cls.resources)
        self.view_kind = view or cls.view_kind
        self.examples = list(examples if examples is not None else cls.examples)
        self.summary = summary or cls.summary or (inspect.getdoc(cls) or "").split("\n")[0]
        self._seed = seed
        self._tools: dict[str, _ToolDef] = {}
        self._store: Store | None = None
        self._ctx: Any = None
        self._snap_n = 0
        self.rng = random.Random(0)
        for klass in reversed(cls.__mro__):
            for val in vars(klass).values():
                meta = getattr(val, "__agentfixture_tool__", None)
                if meta:
                    self._register(val, meta, is_method=True)

    # -- tool registration -----------------------------------------------
    def tool(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        mutating: bool = False,
        risk: str | None = None,
        description: str | None = None,
    ) -> Any:
        """Register a plain function ``fn(state, ...)`` as a tool of this component."""

        def deco(f: Callable[..., Any]) -> Callable[..., Any]:
            meta = {"name": name or f.__name__, "mutating": mutating, "risk": risk, "description": description}
            self._register(f, meta, is_method=False)
            return f

        return deco(fn) if fn is not None else deco

    def _register(self, fn: Callable[..., Any], meta: dict[str, Any], is_method: bool) -> None:
        tname = meta["name"]
        if not _NAME_RE.match(tname):
            raise ValueError(f"Tool name {tname!r} must be lowercase letters, digits and underscores")
        model = _args_model(fn, f"{self.name}_{tname}_args", skip=2 if is_method else 1)
        doc = meta["description"] or inspect.getdoc(fn) or tname.replace("_", " ")
        self._tools[tname] = _ToolDef(tname, fn, doc, meta["mutating"], meta["risk"], model, is_method)

    # -- lifecycle -------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        self._ctx = ctx
        self._store = Store()
        self.rng = random.Random(f"{getattr(ctx, 'seed', 0)}:{self.name}")
        s = State(self, "system")
        self.setup(s)
        self._apply_seed(s)

    def setup(self, s: State) -> None:
        """Override to create the initial records from constructor arguments."""

    def _apply_seed(self, s: State) -> None:
        seed = self._seed
        if seed is None:
            return
        if callable(seed):
            seed(s)
            return
        if isinstance(seed, dict):
            for table, rows in seed.items():
                cls = self._resource_for(table)
                for row in rows:
                    s.add(row if isinstance(row, Resource) else cls.model_validate(row))
            return
        for obj in seed:
            s.add(obj)

    def _resource_for(self, table: str) -> type[Resource]:
        for cls in self.resources:
            if table in (cls.table_name(), cls.__name__):
                return cls
        raise KeyError(f"Component {self.name!r} has no resource table {table!r}")

    def environ(self) -> dict[str, str]:
        """Environment variables agent code should use to reach this component (base URLs, fake tokens).

        Emulator adapters return things like ``AWS_ENDPOINT_URL``; ``run.environ()`` merges every component's.
        """
        return {}

    def stop(self) -> None:
        """Release external resources (servers, containers) when the run stops. State stays readable."""

    def teardown(self) -> None:
        if self._store:
            self._store.close()
            self._store = None

    # -- calling tools ---------------------------------------------------
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=t.name,
                description=t.description,
                input_schema=_strip_titles(t.args_model.model_json_schema()),
                mutating=t.mutating,
                risk=t.risk,
            )
            for t in self._tools.values()
        ]

    def tool_names(self) -> list[str]:
        return list(self._tools)

    def call(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        actor: str = "agent",
        *,
        log_as: tuple[str, dict[str, Any]] | None = None,
    ) -> Any:
        """Call one of this component's tools as ``actor``.

        ``log_as=(op, args)`` records the call in the action log under another tool name and arguments.
        Flavours use it so the log shows the vendor tool the agent called, not the engine tool behind it.
        """
        if self._store is None:
            raise RuntimeError(f"Component {self.name!r} isn't running; use it inside env.run()")
        td = self._tools.get(tool)
        raw = dict(args or {})
        op, logged = log_as if log_as is not None else (tool, raw)
        if td is None:
            err = ToolError("unknown_tool", f"{self.name} has no tool {tool!r}. Tools: {', '.join(self._tools)}")
            self._record(op, logged, None, err, False, actor)
            raise err
        try:
            parsed = td.args_model.model_validate(raw)
        except ValidationError as e:
            err = ToolError("invalid_arguments", _validation_message(e))
            self._record(op, logged, None, err, False, actor)
            raise err from None
        kwargs = {k: getattr(parsed, k) for k in type(parsed).model_fields}
        s = State(self, actor)
        try:
            with self._store.transaction():
                result = td.fn(self, s, **kwargs) if td.is_method else td.fn(s, **kwargs)
        except ToolError as e:
            self._record(op, logged, None, e, False, actor)
            raise
        except Exception as e:  # a bug in the component: log it, then let it surface
            self._record(op, logged, None, ToolError("internal_error", repr(e)), False, actor)
            raise
        out = to_jsonable_python(result)
        self._record(op, logged, out, None, td.mutating or s.dirty, actor)
        if self._ctx is not None:
            for ev in s._events:
                self._ctx.emit(ev)
        return out

    def _record(self, op: str, args: dict[str, Any], result: Any, err: ToolError | None, mutating: bool, actor: str) -> Action | None:
        if self._ctx is None:
            return None
        return self._ctx.record(
            component=self.name,
            op=op,
            args=to_jsonable_python(args),
            result=result,
            error=f"{err.code}: {err.message}" if err else None,
            mutating=mutating,
            actor=actor,
        )

    # -- snapshots and inspection ---------------------------------------
    def snapshot(self) -> str:
        assert self._store is not None
        self._snap_n += 1
        return self._store.snapshot(f"{self.name}-s{self._snap_n}")

    def restore(self, snapshot_id: str) -> None:
        assert self._store is not None
        self._store.restore(snapshot_id)

    def dump(self) -> dict[str, Any]:
        return self._store.dump() if self._store else {}

    def state(self) -> StateView:
        return StateView(self)

    def view(self) -> ViewSpec:
        return ViewSpec(self.view_kind)

    # -- hooks used by humans and the run --------------------------------
    def visible_to(self, handle: str) -> list[str]:
        """Lines of history this person can see (used to brief LLM-driven humans)."""
        return []

    def notify(self, action: Action, handle: str) -> str | None:
        """A one-line notification for ``handle`` about someone else's action, or None."""
        return None

    def describe(self) -> list[str]:
        """A few human-readable lines about the current state (used by ``agentfixture demo`` and reports)."""
        return [f"{table}: {len(rows)}" for table, rows in self.dump().items()]

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name!r} tools={list(self._tools)}>"
