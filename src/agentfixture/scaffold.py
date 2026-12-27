"""``agentfixture new component NAME`` and ``agentfixture new flavour NAME``: ready-to-publish packages."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

PYPROJECT = '''[build-system]
requires = ["hatchling>=1.27"]
build-backend = "hatchling.build"

[project]
name = "agentfixture-{name_dash}"
version = "0.1.0"
description = "A virtual {title} for agentfixture: test AI agents without touching the real {title}."
readme = "README.md"
requires-python = ">=3.10"
license = "Apache-2.0"
dependencies = ["agentfixture>=0.1.0a1"]

[project.optional-dependencies]
dev = ["pytest>=8"]

# This line is what makes `agentfixture components` find your component.
[project.entry-points."agentfixture.components"]
{name} = "agentfixture_{name}:{cls}"

[tool.hatch.build.targets.wheel]
packages = ["src/agentfixture_{name}"]
'''

INIT = '''"""A virtual {title} for agentfixture."""

from __future__ import annotations

from agentfixture.sdk import Component, Resource, State, ToolError, tool


class Item(Resource):
    """One record in the virtual {title}. Rename it and add the fields the real service has."""

    __table__ = "items"
    __prefix__ = "item"
    name: str
    status: str = "open"


class {cls}(Component):
    """A virtual {title}: replace this line with what the agent can do here."""

    name = "{name}"
    resources = [Item]
    examples = [("create_item", {{"name": "first"}}), ("list_items", {{}})]

    @tool
    def list_items(self, s: State, status: str | None = None) -> list[Item]:
        """List items, optionally only those with a given status."""
        return s.all(Item, status=status) if status else s.all(Item)

    @tool(mutating=True)
    def create_item(self, s: State, name: str) -> Item:
        """Create a new item."""
        if not name.strip():
            raise ToolError("invalid_name", "Name can't be empty.")
        return s.add(Item(name=name))

    @tool(mutating=True)
    def close_item(self, s: State, item_id: str) -> Item:
        """Close an item."""
        return s.update(s.require(Item, item_id), status="closed")
'''

TEST = '''from agentfixture import Env
from agentfixture.testkit import conformance

from agentfixture_{name} import {cls}


def test_conformance():
    conformance({cls}())


def test_create_and_list():
    env = Env.builder("test").with_({cls}()).build()
    with env.run() as run:
        run.call("{name}_create_item", {{"name": "hello"}})
        assert run["{name}"].items.where(name="hello").count() == 1
'''

README = '''# agentfixture-{name_dash}

A virtual {title} for [agentfixture](https://github.com/kaykumar/agentfixture), so you can test AI agents
without touching the real {title}.

```python
from agentfixture import Env
from agentfixture_{name} import {cls}

env = Env.builder("my-test").with_({cls}()).build()
with env.run() as run:
    print([t["name"] for t in run.tools()])
```

## Develop

```bash
pip install -e '.[dev]'
pytest
```
'''


def new_component(name: str, where: Path) -> Path:
    name = name.strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", name):
        raise ValueError("Name must start with a letter and use only letters, digits and underscores (2-31 chars)")
    name_dash = name.replace("_", "-")
    cls = "".join(p.capitalize() for p in name.split("_"))
    title = name.replace("_", " ").title()
    root = where / f"agentfixture-{name_dash}"
    if root.exists():
        raise FileExistsError(f"{root} already exists")
    fmt = dict(name=name, name_dash=name_dash, cls=cls, title=title)
    files = {
        "pyproject.toml": PYPROJECT,
        f"src/agentfixture_{name}/__init__.py": INIT,
        "tests/test_component.py": TEST,
        "README.md": README,
    }
    for rel, template in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template.format(**fmt))
    return root


# -- ``agentfixture new flavour NAME --engine ENGINE [--from-mcp schema.json]`` ---------------------------

ENGINES = {
    "chat": ("agentfixture.components", "Chat"),
    "teams": ("agentfixture.components", "Teams"),
    "slack": ("agentfixture.components", "Slack"),
    "email": ("agentfixture.components", "Email"),
    "payments": ("agentfixture.components", "Payments"),
    "bank": ("agentfixture.components", "Bank"),
    "sql": ("agentfixture.components", "SQLDatabase"),
    "crm": ("agentfixture.components", "CRM"),
}

FLAVOUR_PYPROJECT = '''[build-system]
requires = ["hatchling>=1.27"]
build-backend = "hatchling.build"

[project]
name = "agentfixture-{name_dash}"
version = "0.1.0"
description = "{title}-compatible tools for agentfixture, on its {engine_cls} engine."
readme = "README.md"
requires-python = ">=3.10"
license = "Apache-2.0"
dependencies = ["agentfixture>=0.1.0a6"]

[project.optional-dependencies]
dev = ["pytest>=8"]

# This line is what makes `agentfixture components` find your flavour.
[project.entry-points."agentfixture.components"]
{name} = "agentfixture_{name}:{name}_compatible"

[tool.hatch.build.targets.wheel]
packages = ["src/agentfixture_{name}"]
'''

FLAVOUR_INIT = '''"""{title}-compatible tools on agentfixture's {engine_cls} engine.

Generated by ``agentfixture new flavour``. The tool schema in ``{name}.tools.json`` {schema_origin}
Describe the flavour as "compatible with" {title}: it isn't affiliated with or endorsed by {title}.

Check it against the vendor's server with::

    agentfixture capture --command "<command that starts the server>" -o {name}.tools.json
    agentfixture parity agentfixture_{name}:{name}_compatible --against {name}.tools.json{exposed_flag}
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agentfixture.sdk import Flavour, VendorErrors, VendorShape, flavour, from_mcp_schema
from {engine_module} import {engine_cls}

SCHEMA = Path(__file__).parent / "{name}.tools.json"
PREFIX = {prefix!r}  # removed from the vendor's tool names; the run exposes {name}_<tool>

# Vendor tool -> engine tool. Tools with the same name as an engine tool need no entry. Forms:
#   "engine_tool", ("engine_tool", {{"vendor_arg": "engine_arg", "ignored_arg": None}}), ToolMap(...)
MAP: dict[str, Any] = {{{map_body}}}

# Vendor tools the engine can't support yet: map them above, or add them with @flavour.tool.
HIDE: list[str] = [{hide_body}]


def _error_body(code: str, message: str, err: Any) -> Any:
    # TODO: the vendor's error body, e.g. Slack's {{"ok": False, "error": code}}.
    return {{"error": {{"code": code, "message": message}}}}


SHAPE = VendorShape(
    # TODO: the vendor's ids. An IdKind (from agentfixture.sdk) turns the engine's ids into vendor-style ids, and
    # back when the agent sends them: ids={{"item": IdKind(prefixed("itm_"), fields=("id", "item_id"))}}.
    ids={{}},
    # TODO: the vendor's result shapes, per vendor tool: results={{"list_items": ResultMap(key="data")}}, or a
    # function (engine_result, cx) -> vendor_result.
    results={{}},
    # TODO: engine error code -> the vendor's error code, e.g. codes={{"*_not_found": "not_found"}}.
    errors=VendorErrors(_error_body, codes={{}}),
)


def {name}_compatible(*, name: str = "{name}", schema: Any = SCHEMA, vendor_shapes: bool = True,
{pad}**engine_options: Any) -> Flavour:
    """{title}-compatible tools over the ``{engine_cls}`` engine. ``engine_options`` go to ``{engine_cls}``.

    ``vendor_shapes=False`` gives the engine's results, ids and errors instead of the vendor's.
    """
    return flavour(
        {engine_cls}(name=name, **engine_options),
        "{name}",
        name=name,
        tools=from_mcp_schema(schema, strip_prefix=PREFIX),
        map=MAP,
        hide=HIDE,
        summary="{title}-compatible tools (virtual) on the {engine_cls} engine",
        shape=SHAPE if vendor_shapes else None,
    )
'''

FLAVOUR_TEST = '''import json

from agentfixture import Env
from agentfixture.parity import parity
from agentfixture.testkit import conformance

from agentfixture_{name} import HIDE, PREFIX, SCHEMA, {name}_compatible


def test_conformance():
    conformance({name}_compatible())


def test_parity_with_the_vendor_schema():
    report = parity({name}_compatible(), SCHEMA, exposed=PREFIX is not None)
    assert not report.extra and not report.changed, str(report)
    # the only tools missing are the ones still to do (HIDE)
    assert sorted(report.missing) == sorted((PREFIX or "") + t for t in HIDE), str(report)


def test_errors_have_the_vendor_shape():
    flavour = {name}_compatible()
    tool = flavour.tool_names()[0]
    with Env.builder("test").with_(flavour).build().run() as run:
        result = run.handle(f"{{flavour.name}}_{{tool}}", {{"not_an_argument": 1}})
        assert result.is_error
        assert json.loads(result.content)["error"]["code"] == "invalid_arguments"
'''

FLAVOUR_README = '''# agentfixture-{name_dash}

{title}-compatible tools for [agentfixture](https://github.com/kaykumar/agentfixture), on its `{engine_cls}`
engine, so you can test AI agents without touching the real {title}. Not affiliated with or endorsed by {title}.

```python
from agentfixture import Env
from agentfixture_{name} import {name}_compatible

env = Env.builder("my-test").with_({name}_compatible()).build()
with env.run() as run:
    print([t["name"] for t in run.tools()])
```

## Next steps

1. Capture the vendor's real tools: `agentfixture capture --command "<server command>" -o src/agentfixture_{name}/{name}.tools.json`.
2. Fill in `MAP` and `HIDE`, then the vendor's ids, result shapes and errors in `SHAPE`.
3. Keep it honest: `agentfixture parity agentfixture_{name}:{name}_compatible --against <captured file>{exposed_flag}`.

## Develop

```bash
pip install -e '.[dev]'
pytest
```
'''


def _words(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return [w for w in re.split(r"[^a-zA-Z0-9]+", spaced.lower()) if w]


_SYNONYMS = {"read": "get", "fetch": "get", "retrieve": "get", "history": "get", "post": "send", "dm": "direct",
             "users": "people", "user": "people", "person": "people", "members": "people", "member": "people",
             "remove": "delete", "edit": "update", "modify": "update", "add": "create", "new": "create"}


def _norm_word(w: str) -> str:
    w = _SYNONYMS.get(w, w)
    return w[:-1] if w.endswith("s") and len(w) > 3 and w != "people" else w


def _similarity(a: str, b: str) -> float:
    import difflib

    wa, wb = {_norm_word(w) for w in _words(a)}, {_norm_word(w) for w in _words(b)}
    overlap = len(wa & wb) / len(wa | wb) if wa | wb else 0.0
    if overlap:
        return overlap
    return difflib.SequenceMatcher(None, "".join(sorted(wa)), "".join(sorted(wb))).ratio() * 0.5


def _arg_key(name: str) -> str:
    key = "".join(_words(name))
    return key[:-2] if key.endswith("id") and len(key) > 2 else key


def _type(schema: Any) -> Any:
    return schema.get("type") if isinstance(schema, dict) else None


def _guess_args(vendor: dict[str, Any], engine: dict[str, Any], required: list[str]) -> dict[str, str | None]:
    """Vendor argument -> engine argument (None: accept and ignore), for the arguments whose names differ."""
    vendor_args, engine_args = list(vendor), list(engine)
    renames: dict[str, str | None] = {}
    free = [e for e in engine_args if e not in vendor_args]
    for v in vendor_args:
        if v in engine_args:
            continue
        match = next((e for e in free if _arg_key(e) == _arg_key(v)), None)
        if match is None:
            scored = sorted(((_similarity(v, e), e) for e in free), reverse=True)
            match = scored[0][1] if scored and scored[0][0] >= 0.5 else None
        renames[v] = match
        if match is not None:
            free.remove(match)
    # one required engine argument nobody reached and one leftover vendor argument of the same type: pair them
    left = [v for v, t in renames.items() if t is None]
    unreached = [r for r in required if r in free]
    if len(left) == 1 and len(unreached) == 1 and _type(vendor[left[0]]) == _type(engine[unreached[0]]):
        renames[left[0]] = unreached[0]
    return renames


def _plan(name: str, engine: Any, vendor_specs: list[Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Guess a map entry for each vendor tool. Returns (map, hidden tool -> reason)."""
    from .sdk.flavour import Flavour

    engine_specs = {t.name: t for t in engine.tools()}
    mapping: dict[str, Any] = {}
    hidden: dict[str, str] = {}
    for vs in vendor_specs:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", vs.name):
            hidden[vs.name] = "the name isn't valid for model APIs; map a valid name to an engine tool instead"
            continue
        if vs.name in engine_specs:
            candidates = [vs.name]
        else:
            scored = sorted(((_similarity(vs.name, e), e) for e in engine_specs), reverse=True)
            candidates = [e for score, e in scored[:3] if score >= 0.25]
        vendor_props = vs.input_schema.get("properties", {})
        vendor_args = list(vendor_props)
        entry: Any = None
        best = -1.0
        for target in candidates:
            es = engine_specs[target].input_schema
            renames = _guess_args(vendor_props, es.get("properties", {}), list(es.get("required", [])))
            if any(renames.get(v, v) is None for v in vs.input_schema.get("required", [])):
                continue  # dropping an argument the vendor requires would be a wrong guess
            guess: Any = (target, renames) if renames else target
            try:
                Flavour(engine, name, tools=[vs], map={vs.name: guess})
            except ValueError:
                continue
            mapped = sum(1 for v in vendor_args if renames.get(v, v) is not None) / (len(vendor_args) or 1)
            score = _similarity(vs.name, target) + mapped
            if score > best:
                entry, best = guess, score
        if entry is None:
            hidden[vs.name] = "no engine tool matches" if not candidates else "couldn't map its arguments to an engine tool"
        elif entry != vs.name:
            mapping[vs.name] = entry
    return mapping, hidden


def _render_map(mapping: dict[str, Any]) -> str:
    if not mapping:
        return ""
    lines = []
    for vname, entry in mapping.items():
        note = ""
        if isinstance(entry, tuple):
            ignored = [v for v, e in entry[1].items() if e is None]
            note = f"  # TODO: check the guess; ignored: {', '.join(ignored)}" if ignored else "  # TODO: check the guess"
        else:
            note = "  # TODO: check the guess"
        lines.append(f"    {vname!r}: {entry!r},{note}")
    return "\n" + "\n".join(lines) + "\n"


def _render_hide(hidden: dict[str, str]) -> str:
    if not hidden:
        return ""
    return "\n" + "\n".join(f"    {n!r},  # TODO: {why}" for n, why in hidden.items()) + "\n"


def _engine(engine: str) -> tuple[str, str, Any]:
    import importlib

    if engine in ENGINES:
        module, cls_name = ENGINES[engine]
    elif ":" in engine:
        module, _, cls_name = engine.partition(":")
    else:
        raise ValueError(f"Unknown engine {engine!r}. Engines: {', '.join(ENGINES)}, or module:Class")
    try:
        cls = getattr(importlib.import_module(module), cls_name)
    except (ImportError, AttributeError) as e:
        raise ValueError(f"Can't load engine {engine!r}: {e}") from None
    return module, cls_name, cls


def new_flavour(name: str, where: Path, *, engine: str = "chat", from_mcp: str | Path | None = None) -> Path:
    """Create ``agentfixture-<name>/``: a flavour package over ``engine``, with its schema, test and README.

    With ``from_mcp`` (a captured ``tools/list``, see ``agentfixture capture``), the flavour offers those tools
    and the map is guessed from the names; tools it can't map are listed in ``HIDE``. Without it, the schema
    starts as the engine's own tools under the flavour's name.
    """
    import json

    from .sdk.flavour import from_mcp_schema

    name = name.strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", name):
        raise ValueError("Name must start with a letter and use only letters, digits and underscores (2-31 chars)")
    module, cls_name, cls = _engine(engine)
    eng = cls(name=name)
    root = where / f"agentfixture-{name.replace('_', '-')}"
    if root.exists():
        raise FileExistsError(f"{root} already exists")
    title = name.replace("_", " ").title()
    if from_mcp is not None:
        raw = json.loads(Path(from_mcp).read_text(encoding="utf-8"))
        specs = from_mcp_schema(raw)
        prefix = f"{name}_" if specs and all(s.name.startswith(f"{name}_") for s in specs) else None
        mapping, hidden = _plan(name, eng, from_mcp_schema(raw, strip_prefix=prefix))
        origin = f"was captured from the vendor's server ({Path(from_mcp).name})."
    else:
        raw = {"_note": f"Starter schema: the {cls_name} engine's tools under {title}'s name. Replace it with the "
                        "vendor's real tools (agentfixture capture) and fill in MAP.",
               "tools": [{"name": f"{name}_{t.name}", "description": t.description, "inputSchema": t.input_schema}
                         for t in eng.tools()]}
        prefix, mapping, hidden = f"{name}_", {}, {}
        origin = f"is a starter: the {cls_name} engine's own tools. Replace it with the vendor's."
    fmt = dict(name=name, name_dash=name.replace("_", "-"), title=title, engine_cls=cls_name,
               engine_module=module, prefix=prefix, schema_origin=origin, map_body=_render_map(mapping),
               hide_body=_render_hide(hidden), exposed_flag=" --exposed" if prefix else "",
               pad=" " * (len(f"def {name}_compatible(")))
    files = {
        "pyproject.toml": FLAVOUR_PYPROJECT.format(**fmt),
        f"src/agentfixture_{name}/__init__.py": FLAVOUR_INIT.format(**fmt),
        f"src/agentfixture_{name}/{name}.tools.json": json.dumps(raw, indent=2) + "\n",
        "tests/test_flavour.py": FLAVOUR_TEST.format(**fmt),
        "README.md": FLAVOUR_README.format(**fmt),
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root
