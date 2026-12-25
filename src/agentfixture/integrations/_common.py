"""Pieces every framework adapter shares: one callable per tool, and a pydantic model per input schema."""

from __future__ import annotations

import asyncio
import json
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, create_model

_locks: "weakref.WeakKeyDictionary[Any, threading.RLock]" = weakref.WeakKeyDictionary()
_locks_guard = threading.Lock()


def run_lock(run: Any) -> threading.RLock:
    """One lock per run: frameworks may call tools from several threads, and a run isn't thread-safe."""
    with _locks_guard:
        lock = _locks.get(run)
        if lock is None:
            lock = _locks[run] = threading.RLock()
        return lock


@dataclass
class AgentTool:
    """One of the run's tools as a plain callable, the shape most frameworks wrap.

    ``tool(**kwargs)`` and ``await tool.acall(**kwargs)`` return the text to give the model (JSON for results,
    an ``{"error": ..., "message": ...}`` JSON object for tool errors, never an exception), exactly like
    ``run.handle()``. ``invoke(args)`` returns the ``ToolResult`` when an adapter needs ``is_error``.
    """

    run: Any = field(repr=False)
    name: str
    description: str
    input_schema: dict[str, Any]

    def invoke(self, args: dict[str, Any] | None = None) -> Any:
        """Call the tool; returns ``run.handle``'s ``ToolResult``. Optional arguments sent as ``None`` are dropped,
        since frameworks often fill every model field."""
        required = set(self.input_schema.get("required") or [])
        clean = {k: v for k, v in dict(args or {}).items() if v is not None or k in required}
        with run_lock(self.run):
            return self.run.handle(self.name, clean)

    def __call__(self, **kwargs: Any) -> str:
        return self.invoke(kwargs).content

    async def ainvoke(self, args: dict[str, Any] | None = None) -> Any:
        return await asyncio.to_thread(self.invoke, args)

    async def acall(self, **kwargs: Any) -> str:
        return (await self.ainvoke(kwargs)).content

    def model(self) -> type[BaseModel]:
        """A pydantic model of the input schema (for frameworks that want ``args_schema`` classes)."""
        return args_model(self.name, self.input_schema)


def agent_tools(run: Any, *, include_world_tools: bool = True) -> list[AgentTool]:
    """Every tool in the run as an ``AgentTool``."""
    if not getattr(run, "_started", True):
        run.start()
    return [AgentTool(run, t["name"], t["description"], t["input_schema"])
            for t in run.tools(format="raw", include_world_tools=include_world_tools)]


_SIMPLE = {"string": str, "integer": int, "number": float, "boolean": bool, "null": type(None)}


def _py_type(schema: dict[str, Any], name: str) -> Any:
    if not isinstance(schema, dict):
        return Any  # pragma: no cover - callers pass dicts
    if "enum" in schema and schema["enum"] and all(isinstance(v, (str, int, bool)) for v in schema["enum"]):
        return Literal[tuple(schema["enum"])]
    t = schema.get("type")
    if isinstance(t, list):  # ["string", "null"]
        kinds = [k for k in t if k != "null"]
        inner = _py_type({**schema, "type": kinds[0]}, name) if len(kinds) == 1 else Any
        return Optional[inner] if "null" in t else inner
    for key in ("anyOf", "oneOf"):
        if key in schema:
            opts = [o for o in schema[key] if isinstance(o, dict)]
            non_null = [o for o in opts if o.get("type") != "null"]
            inner = _py_type(non_null[0], name) if len(non_null) == 1 else Any
            return Optional[inner] if len(non_null) < len(opts) else inner
    if t in _SIMPLE:
        return _SIMPLE[t]
    if t == "array":
        return list[_py_type(schema.get("items") or {}, name + "_item")]
    if t == "object":
        if schema.get("properties"):
            return args_model(name, schema)
        return dict[str, Any]
    return Any


def _model_name(name: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in name.replace("-", "_").split("_") if p) or "Args"


def args_model(name: str, schema: dict[str, Any]) -> type[BaseModel]:
    """A pydantic model for a JSON schema object: required fields, defaults, enums, arrays and nested objects.

    Property names that aren't valid Python identifiers or would shadow ``BaseModel`` get a safe field name and
    keep the original as the alias: use ``model_dump(by_alias=True, exclude_none=True)`` to get the arguments back.

    Unknown or exotic constructs become ``Any`` rather than failing, so every tool still gets a model; the
    run validates the real arguments either way.
    """
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    fields: dict[str, Any] = {}
    for prop, sub in props.items():
        sub = sub if isinstance(sub, dict) else {}
        typ = _py_type(sub, f"{name}_{prop}")
        desc = sub.get("description")
        # A property called "json", "schema" or "model_x" would shadow BaseModel; keep its name as the alias.
        safe = prop if prop.isidentifier() and not prop.startswith("model_") and not hasattr(BaseModel, prop) \
            else f"field_{len(fields)}"
        alias = {"alias": prop} if safe != prop else {}
        if prop in required:
            fields[safe] = (typ, Field(..., description=desc, **alias))
        else:
            default = sub.get("default")
            fields[safe] = (Optional[typ], Field(json.loads(json.dumps(default)) if default is not None else None,
                                                 description=desc, **alias))
    config = ConfigDict(extra="allow", populate_by_name=True, protected_namespaces=())
    model = create_model(_model_name(name), __config__=config, **fields)
    model.__doc__ = (schema or {}).get("description") or None
    return model
