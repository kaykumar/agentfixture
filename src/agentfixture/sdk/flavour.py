"""Vendor flavours: make a generic engine component look like one vendor's tools.

An engine (``Chat``, ``Payments``, a brokerage...) holds the domain logic and state. A flavour is a
thin face over it with the vendor's tool names, descriptions and argument names::

    from agentfixture.components import Chat
    from agentfixture.sdk import ToolMap, flavour, from_mcp_schema

    slack = flavour(
        Chat(["general"]), "slack",
        tools=from_mcp_schema("slack.tools.json", strip_prefix="slack_"),   # vendor names, descriptions, schemas
        map={
            "get_channel_history": ("read_channel", {"channel_id": "channel"}),
            "post_message": ToolMap("post_message", args={"channel_id": "channel", "thread_ts": None}),
        },
    )

How a vendor tool maps to an engine tool (the values of ``map``):

* ``"engine_tool"``: same argument names.
* ``("engine_tool", {"vendor_arg": "engine_arg"})``: rename arguments. Map a vendor argument to ``None``
  to accept it and ignore it (the engine has nothing to do with it). Arguments you don't list keep their names.
* ``ToolMap("engine_tool", args=..., defaults=..., description=..., schema=..., mutating=..., risk=...)``
  for everything else. ``args`` may also be a function ``vendor_args -> engine_args``.

Tool names follow model-API rules: letters, digits, ``_`` and ``-`` (``^[a-zA-Z0-9_-]+$``), and the name the
run exposes, ``<component>_<tool>``, must fit in 64 characters. Vendor names may use capitals and hyphens.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Union

from pydantic import ValidationError

from ..spec import Action, ToolSpec, ViewSpec
from .component import Component, StateView, ToolError
from .vendor import ShapeContext, VendorIds, VendorShape

MAX_EXPOSED_NAME = 64
_VENDOR_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


@dataclass(frozen=True)
class ToolMap:
    """How one vendor tool maps onto an engine tool.

    ``args`` renames vendor arguments to engine arguments (``None`` means "accept and ignore"), or is a
    function that turns the vendor's arguments into the engine's. ``defaults`` fills engine arguments the
    vendor call doesn't give. ``description`` and ``schema`` set what the agent sees when there is no
    captured vendor schema. ``mutating`` and ``risk`` override the engine tool's.
    """

    engine: str
    args: Union[Mapping[str, Union[str, None]], Callable[[dict[str, Any]], dict[str, Any]], None] = None
    defaults: Mapping[str, Any] = field(default_factory=dict)
    description: str | None = None
    schema: dict[str, Any] | None = None
    mutating: bool | None = None
    risk: str | None = None

    def translate(self, vendor_args: dict[str, Any]) -> dict[str, Any]:
        """Vendor arguments -> engine arguments."""
        if callable(self.args):
            out = dict(self.args(dict(vendor_args)))
        else:
            renames = self.args or {}
            out = {}
            for k, v in vendor_args.items():
                target = renames.get(k, k)
                if target is not None:
                    out[target] = v
        return {**dict(self.defaults), **out}

    def vendor_name_of(self, engine_arg: str) -> str:
        if isinstance(self.args, Mapping):
            for v, e in self.args.items():
                if e == engine_arg:
                    return v
        return engine_arg

    def untranslate(self, engine_args: dict[str, Any]) -> dict[str, Any] | None:
        """Engine arguments -> vendor arguments, or None when the mapping is a function."""
        if callable(self.args):
            return None
        return {self.vendor_name_of(k): v for k, v in engine_args.items() if k not in self.defaults}


MapValue = Union[str, tuple, ToolMap]


def _coerce(vendor: str, value: MapValue) -> ToolMap:
    if isinstance(value, ToolMap):
        return value
    if isinstance(value, str):
        return ToolMap(value)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
        return ToolMap(value[0], args=value[1])
    raise TypeError(
        f"map[{vendor!r}] must be an engine tool name, (engine_tool, {{vendor_arg: engine_arg}}) or a ToolMap; "
        f"got {value!r}"
    )


@dataclass
class _Route:
    spec: ToolSpec
    map: ToolMap
    vendor_schema: bool  # True when the input schema came from the vendor, not derived from the engine


# -- loading captured vendor schemas -------------------------------------------------------------------


def from_mcp_schema(source: Any, *, strip_prefix: str | None = None) -> list[ToolSpec]:
    """Load vendor tool specs from a captured MCP ``tools/list`` result.

    ``source`` is a path to a JSON file, or already-loaded data: ``{"tools": [...]}``, a JSON-RPC response
    ``{"result": {"tools": [...]}}`` or a bare list of tools. Each tool has ``name``, ``description`` and
    ``inputSchema``. ``strip_prefix`` removes a prefix from every tool name, for vendors whose tool names
    start with the vendor name (``slack_post_message``): name the flavour ``slack`` and the run exposes the
    original names again.
    """
    data = source
    if isinstance(source, (str, Path)):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "result" in data and isinstance(data["result"], dict):
        data = data["result"]
    if isinstance(data, dict):
        if "tools" not in data:
            raise ValueError("A tools/list result needs a 'tools' list")
        data = data["tools"]
    if not isinstance(data, list):
        raise ValueError(f"Expected a list of tools, got {type(data).__name__}")
    specs = []
    for item in data:
        spec = _as_spec(item)
        if strip_prefix and spec.name.startswith(strip_prefix):
            spec.name = spec.name[len(strip_prefix):]
        specs.append(spec)
    return specs


def _as_spec(item: Any) -> ToolSpec:
    if isinstance(item, ToolSpec):
        return copy.deepcopy(item)
    if hasattr(item, "model_dump"):  # an mcp.types.Tool
        item = item.model_dump(by_alias=True, exclude_none=True)
    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
        raise ValueError(f"Each tool needs at least a 'name': {item!r}")
    schema = item.get("inputSchema", item.get("input_schema")) or {"type": "object", "properties": {}}
    return ToolSpec(name=item["name"], description=item.get("description") or "", input_schema=copy.deepcopy(schema))


# -- the flavour component -----------------------------------------------------------------------------


class Flavour(Component):
    """A component that offers a vendor's tools on top of a generic engine component.

    State, snapshots, views and the hooks humans use all come from the engine. Calls go to the engine;
    the action log records the vendor tool name and the arguments the agent sent.
    """

    def __init__(
        self,
        engine: Component,
        vendor: str,
        *,
        tools: Iterable[Any] | None = None,
        map: Mapping[str, MapValue] | None = None,
        descriptions: Mapping[str, str] | None = None,
        name: str | None = None,
        hide: Iterable[str] | None = None,
        examples: Iterable[tuple[str, dict[str, Any]]] | None = None,
        summary: str | None = None,
        shape: VendorShape | None = None,
    ):
        if not isinstance(engine, Component):
            raise TypeError(f"flavour() needs an engine component instance, got {type(engine).__name__}")
        eng = copy.deepcopy(engine)
        super().__init__(
            name or re.sub(r"[^a-z0-9_]", "_", vendor.lower()),
            resources=eng.resources,
            view=eng.view_kind,
            summary=summary or f"{vendor}-compatible tools on the {eng.kind or type(eng).__name__} engine",
        )
        eng.name = self.name
        self.engine = eng
        self.vendor = vendor
        self.kind = eng.kind
        self._routes: dict[str, _Route] = {}
        self._build(tools, dict(map or {}), dict(descriptions or {}), set(hide or ()))
        self.examples = list(examples) if examples is not None else self._translated_examples()
        if shape is not None and not isinstance(shape, VendorShape):
            raise TypeError(f"shape must be a VendorShape, got {type(shape).__name__}")
        self.shape = shape
        if shape is not None:
            stray = sorted(set(shape.results) - set(self._routes))
            if stray:
                raise ValueError(f"shape.results names tools this flavour doesn't offer: {', '.join(stray)}")
        self.vendor_ids = VendorIds(shape.ids if shape else {})

    # -- building the vendor surface ------------------------------------------------------------------
    def _build(self, tools: Iterable[Any] | None, raw_map: dict[str, MapValue], descriptions: dict[str, str],
               hidden: set[str]) -> None:
        maps = {k: _coerce(k, v) for k, v in raw_map.items()}
        engine_specs = {t.name: t for t in self.engine.tools()}
        known: set[str] = set(engine_specs) | set(maps)
        if tools is not None:
            vendor_specs = [_as_spec(t) for t in tools]
            names = [t.name for t in vendor_specs]
            dupes = sorted({n for n in names if names.count(n) > 1})
            if dupes:
                raise ValueError(f"The vendor schema lists these tools more than once: {', '.join(dupes)}")
            stray = [k for k in maps if k not in names]
            if stray:
                raise ValueError(f"map names tools that aren't in the vendor schema: {', '.join(stray)}")
            known |= set(names)
            for vs in vendor_specs:
                if vs.name in hidden:
                    continue
                tm = maps.get(vs.name) or (ToolMap(vs.name) if vs.name in engine_specs else None)
                if tm is None:
                    raise ValueError(
                        f"Vendor tool {vs.name!r} has no engine tool. Map it, e.g. map={{{vs.name!r}: '<engine tool>'}}, "
                        f"or leave it out with hide=[{vs.name!r}]. Engine tools: {', '.join(engine_specs)}"
                    )
                desc = descriptions.get(vs.name) or tm.description or vs.description
                self._add(vs.name, tm, engine_specs, desc, tm.schema or vs.input_schema, vendor_schema=True)
        else:
            for vname, tm in maps.items():
                if vname in hidden:
                    continue
                es = self._engine_spec(vname, tm, engine_specs)
                desc = descriptions.get(vname) or tm.description or es.description
                schema = tm.schema or self._derive_schema(vname, tm, es)
                self._add(vname, tm, engine_specs, desc, schema, vendor_schema=tm.schema is not None)
            targets = {tm.engine for tm in maps.values()}
            for ename, es in engine_specs.items():
                if ename in targets or ename in hidden or ename in self._routes:
                    continue
                self._add(ename, ToolMap(ename), engine_specs, descriptions.get(ename) or es.description,
                          es.input_schema, vendor_schema=False)
        unknown_hide = sorted(hidden - known)
        if unknown_hide:
            raise ValueError(f"hide names tools that don't exist: {', '.join(unknown_hide)}")
        unknown_desc = sorted(set(descriptions) - set(self._routes))
        if unknown_desc:
            raise ValueError(f"descriptions names tools this flavour doesn't offer: {', '.join(unknown_desc)}")
        if not self._routes:
            raise ValueError(f"Flavour {self.name!r} would offer no tools")

    def _engine_spec(self, vname: str, tm: ToolMap, engine_specs: dict[str, ToolSpec]) -> ToolSpec:
        es = engine_specs.get(tm.engine)
        if es is None:
            raise ValueError(
                f"Vendor tool {vname!r} maps to {tm.engine!r}, which the {type(self.engine).__name__} engine "
                f"doesn't have. Engine tools: {', '.join(engine_specs)}"
            )
        return es

    def _add(self, vname: str, tm: ToolMap, engine_specs: dict[str, ToolSpec], description: str,
             schema: dict[str, Any], *, vendor_schema: bool) -> None:
        if not _VENDOR_NAME_RE.match(vname):
            raise ValueError(
                f"Tool name {vname!r} isn't valid for model APIs: use letters, digits, '_' and '-' only. "
                "Rename it with map={'<valid name>': ...} (parity will show the difference)."
            )
        if vname in self._tools:
            raise ValueError(f"Flavour {self.name!r} already has a tool {vname!r}")
        exposed = f"{self.name}_{vname}"
        if len(exposed) > MAX_EXPOSED_NAME:
            raise ValueError(f"Tool name {exposed!r} is longer than {MAX_EXPOSED_NAME} characters")
        es = self._engine_spec(vname, tm, engine_specs)
        params = set(es.input_schema.get("properties", {}))
        required = set(es.input_schema.get("required", []))
        if isinstance(tm.args, Mapping):
            seen: dict[str, str] = {}
            for v, e in tm.args.items():
                if e is None:
                    continue
                if e not in params:
                    raise ValueError(f"{vname}: maps {v!r} to {e!r}, which engine tool {tm.engine!r} doesn't take")
                if e in seen:
                    raise ValueError(f"{vname}: {seen[e]!r} and {v!r} both map to engine argument {e!r}")
                seen[e] = v
        bad_defaults = sorted(set(tm.defaults) - params)
        if bad_defaults:
            raise ValueError(f"{vname}: defaults for arguments engine tool {tm.engine!r} doesn't take: {bad_defaults}")
        if vendor_schema and not callable(tm.args):
            vendor_props = list(schema.get("properties", {}))
            renames = tm.args or {}
            reached = set(tm.defaults)
            for p in vendor_props:
                target = renames.get(p, p)
                if target is None:
                    continue
                if target not in params:
                    raise ValueError(
                        f"Vendor tool {vname!r} takes {p!r}, which engine tool {tm.engine!r} has no argument for. "
                        f"Map it to an engine argument, or to None to accept and ignore it: "
                        f"map={{{vname!r}: ({tm.engine!r}, {{{p!r}: None}})}}"
                    )
                reached.add(target)
            unreachable = sorted(required - reached)
            if unreachable:
                raise ValueError(
                    f"Engine tool {tm.engine!r} needs {unreachable}, but vendor tool {vname!r} never sends "
                    "them. Map a vendor argument to them, or give them ToolMap(defaults=...)."
                )
        spec = ToolSpec(
            name=vname,
            description=description,
            input_schema=copy.deepcopy(schema),
            mutating=es.mutating if tm.mutating is None else tm.mutating,
            risk=es.risk if tm.risk is None else tm.risk,
        )
        self._routes[vname] = _Route(spec, tm, vendor_schema)

    @staticmethod
    def _derive_schema(vname: str, tm: ToolMap, es: ToolSpec) -> dict[str, Any]:
        if callable(tm.args):
            raise ValueError(f"{vname}: a function argument mapping needs ToolMap(schema=...) or a vendor schema")
        schema = copy.deepcopy(es.input_schema)
        rename = {e: v for v, e in (tm.args or {}).items() if e is not None}
        props = schema.get("properties", {})
        new_props: dict[str, Any] = {}
        for k, val in props.items():
            key = rename.get(k, k)
            if key in new_props:
                raise ValueError(f"{vname}: two engine arguments would both be called {key!r}")
            new_props[key] = val
        if "properties" in schema:
            schema["properties"] = new_props
        if "required" in schema:
            schema["required"] = [rename.get(r, r) for r in schema["required"] if r not in tm.defaults]
            if not schema["required"]:
                del schema["required"]
        return schema

    def _translated_examples(self) -> list[tuple[str, dict[str, Any]]]:
        out = []
        for tool, args in self.engine.examples:
            for vname, r in self._routes.items():
                if r.map.engine == tool:
                    vargs = r.map.untranslate(args)
                    props = r.spec.input_schema.get("properties")
                    required = set(r.spec.input_schema.get("required", []))
                    # skip examples the vendor's arguments can't express
                    if vargs is not None and (props is None or set(vargs) <= set(props)) and required <= set(vargs):
                        out.append((vname, vargs))
                    break
        return out

    # -- lifecycle --------------------------------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        self._ctx = ctx
        self.vendor_ids = VendorIds(self.shape.ids if self.shape else {})  # ids are per run
        self.engine.provision(ctx)
        self._store = self.engine._store
        self.rng = self.engine.rng

    def teardown(self) -> None:
        self.engine.teardown()
        self._store = None

    # -- tools ------------------------------------------------------------------------------------
    def tools(self) -> list[ToolSpec]:
        return [copy.deepcopy(r.spec) for r in self._routes.values()] + super().tools()

    def tool_names(self) -> list[str]:
        return list(self._routes) + list(self._tools)

    def _register(self, fn: Callable[..., Any], meta: dict[str, Any], is_method: bool) -> None:
        # ``@my_flavour.tool`` adds a vendor tool the engine has no equivalent for. Its State reads and
        # writes the engine's records.
        if meta["name"] in self.__dict__.get("_routes", {}):
            raise ValueError(f"Flavour {self.name!r} already has a tool {meta['name']!r}")
        super()._register(fn, meta, is_method)

    def engine_tool(self, vendor_tool: str) -> str:
        """The engine tool behind a vendor tool."""
        return self._routes[vendor_tool].map.engine

    def call(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        actor: str = "agent",
        *,
        log_as: tuple[str, dict[str, Any]] | None = None,
    ) -> Any:
        """Call a vendor tool. People and scripts (any actor but the agent) may also use the engine's tool names.

        With a vendor shape, vendor ids in the arguments become engine ids, and the agent gets the vendor's
        result shape and error body. The action log keeps the engine's result and error code.
        """
        eng = self.engine
        if eng._store is None:
            raise RuntimeError(f"Component {self.name!r} isn't running; use it inside env.run()")
        raw = dict(args or {})
        op, logged = log_as if log_as is not None else (tool, raw)
        if actor != "agent" and tool in eng._tools:
            return eng.call(tool, raw, actor, log_as=log_as)
        if self.shape is None:
            return self._call_vendor(tool, raw, actor, op, logged)
        cx = ShapeContext(self, tool, raw, actor)
        try:
            result = self._call_vendor(tool, raw, actor, op, logged)
        except ToolError as e:
            raise self.shape.shape_error(e, cx) from None
        return self.shape.shape_result(result, cx)

    def _call_vendor(self, tool: str, raw: dict[str, Any], actor: str, op: str, logged: dict[str, Any]) -> Any:
        eng = self.engine
        args = self.vendor_ids.inbound(raw, self.shape.scan) if self.shape is not None else raw
        if tool in self._tools:
            return super().call(tool, args, actor, log_as=(op, logged))
        route = self._routes.get(tool)
        if route is None:
            err = ToolError("unknown_tool", f"{self.name} has no tool {tool!r}. Tools: {', '.join(self.tool_names())}")
            eng._record(op, logged, None, err, False, actor)
            raise err
        try:
            engine_args = self._translate(route, args)
        except ToolError as e:
            eng._record(op, logged, None, e, False, actor)
            raise
        except Exception as e:  # a bug in a mapping function: log it, then let it surface
            eng._record(op, logged, None, ToolError("internal_error", repr(e)), False, actor)
            raise
        return eng.call(route.map.engine, engine_args, actor, log_as=(op, logged))

    # -- vendor ids ---------------------------------------------------------------------------------
    def vendor_id(self, kind: str, engine_id: str, **hint: Any) -> str:
        """The vendor id this run gives an engine id (``slack.vendor_id("channel", "general")``).

        Works during a run; the id is then accepted in arguments like any id the agent was given.
        """
        if self._ctx is None:
            raise RuntimeError(f"Component {self.name!r} isn't running; vendor ids are made per run")
        return self.vendor_ids.to_vendor(kind, engine_id, ShapeContext(self), **hint)

    def engine_id(self, vendor_id: str, kind: str | None = None) -> str:
        """The engine id behind a vendor id this run handed out (anything else comes back unchanged)."""
        return self.vendor_ids.to_engine(kind, vendor_id)

    def _translate(self, route: _Route, raw: dict[str, Any]) -> dict[str, Any]:
        tm = route.map
        schema = route.spec.input_schema
        props = schema.get("properties")
        problems = [f"{k}: Extra inputs are not permitted" for k in raw if props is not None and k not in props]
        problems += [f"{k}: Field required" for k in schema.get("required", []) if k not in raw]
        if problems:
            raise ToolError("invalid_arguments", "; ".join(problems))
        engine_args = tm.translate(raw)
        td = self.engine._tools[tm.engine]
        try:
            td.args_model.model_validate(engine_args)
        except ValidationError as e:
            parts = []
            for err in e.errors():
                loc = [str(x) for x in err.get("loc", ())]
                if loc:
                    loc[0] = tm.vendor_name_of(loc[0])
                parts.append(f"{'.'.join(loc) or 'arguments'}: {err.get('msg')}")
            raise ToolError("invalid_arguments", "; ".join(parts)) from None
        return engine_args

    # -- state, snapshots and views come from the engine ------------------------------------------
    def snapshot(self) -> str:
        return self.engine.snapshot()

    def restore(self, snapshot_id: str) -> None:
        self.engine.restore(snapshot_id)

    def dump(self) -> dict[str, Any]:
        return self.engine.dump()

    def state(self) -> StateView:
        return self.engine.state()

    def view(self) -> ViewSpec:
        v = self.engine.view()
        return ViewSpec(v.kind, {**v.options, "vendor": self.vendor})

    # -- hooks used by humans and the run ---------------------------------------------------------
    def _engine_action(self, action: Action) -> Action:
        """The action as the engine would have logged it, so the engine's hooks understand it."""
        if action.actor != "agent" and action.op in self.engine._tools:
            return action
        route = self._routes.get(action.op)
        if route is None:
            return action
        try:
            raw = self.vendor_ids.inbound(action.args, self.shape.scan) if self.shape is not None else action.args
            args = route.map.translate(raw)
        except Exception:
            args = action.args
        return Action(action.seq, action.t, action.component, route.map.engine, args, action.result,
                      action.error, action.mutating, action.actor)

    def visible_to(self, handle: str) -> list[str]:
        return self.engine.visible_to(handle)

    def notify(self, action: Action, handle: str) -> str | None:
        return self.engine.notify(self._engine_action(action), handle)

    def describe(self) -> list[str]:
        return self.engine.describe()

    def __getattr__(self, name: str) -> Any:
        # Anything else (``channel_names``, helper methods...) comes from the engine.
        if name.startswith("_"):
            raise AttributeError(name)
        engine = self.__dict__.get("engine")
        if engine is None:
            raise AttributeError(name)
        return getattr(engine, name)

    def __repr__(self) -> str:
        return f"<Flavour {self.name!r} ({self.vendor} on {type(self.engine).__name__}) tools={list(self._routes)}>"


def flavour(
    engine: Component,
    vendor: str,
    *,
    tools: Iterable[Any] | None = None,
    map: Mapping[str, MapValue] | None = None,
    descriptions: Mapping[str, str] | None = None,
    name: str | None = None,
    hide: Iterable[str] | None = None,
    examples: Iterable[tuple[str, dict[str, Any]]] | None = None,
    summary: str | None = None,
    shape: VendorShape | None = None,
) -> Flavour:
    """Make ``engine`` (a component instance) look like ``vendor``'s tools.

    * ``tools``: the vendor's tool specs, usually ``from_mcp_schema(...)``. When given, the flavour offers
      exactly these tools, with their descriptions and input schemas copied verbatim. Each must map to an
      engine tool, through ``map`` or by having the same name; leave out the ones you can't support with ``hide``.
    * ``map``: vendor tool name -> engine tool (see the module docs for the forms). Without ``tools``, the
      flavour offers the mapped tools plus every engine tool nobody mapped to, under its own name.
    * ``descriptions``: replace the description of some tools.
    * ``hide``: tool names to leave out (engine tools or vendor tools).
    * ``name``: the component name in the run (default: ``vendor``). The run exposes ``<name>_<tool>``.
    * ``examples``: example calls for conformance (default: the engine's examples, translated).
    * ``shape``: a ``VendorShape`` with the vendor's ids, result shapes and error bodies. Without it,
      results, ids and errors are the engine's.
    """
    return Flavour(engine, vendor, tools=tools, map=map, descriptions=descriptions, name=name, hide=hide,
                   examples=examples, summary=summary, shape=shape)
