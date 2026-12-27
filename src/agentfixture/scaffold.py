"""``agentfixture new component|flavour|adapter NAME``: ready-to-publish packages."""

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


# -- ``agentfixture new adapter NAME --image IMAGE --port PORT [--ready-path /health] [--binary CMD]`` ---------------
# Templates use __TOKENS__ (not str.format), because the generated code is full of braces.

ADAPTER_PYPROJECT = '''[build-system]
requires = ["hatchling>=1.27"]
build-backend = "hatchling.build"

[project]
name = "agentfixture-__NAME_DASH__"
version = "0.1.0"
description = "__TITLE__ for agentfixture: each agent run gets its own __TITLE__ emulator (__IMAGE__)."
readme = "README.md"
requires-python = ">=3.10"
license = "Apache-2.0"
dependencies = ["agentfixture>=__AF_VERSION__"]

[project.optional-dependencies]
dev = ["pytest>=8"]

# This line is what makes `agentfixture components` (and agentfixture.yaml, scenarios) find your adapter.
[project.entry-points."agentfixture.components"]
__NAME__ = "agentfixture___NAME__:__CLS__"

[tool.hatch.build.targets.wheel]
packages = ["src/agentfixture___NAME__"]
'''

ADAPTER_INIT = '''"""__TITLE__ for agentfixture: an adapter that runs the __TITLE__ emulator for each agent run.

Generated by ``agentfixture new adapter``. Each run starts its own emulator (the ``__IMAGE__`` container, or a
local program with ``__CLS__(binary=...)``), hands agent code its address through ``run.environ()`` (behind a
recording proxy, so the requests agent code sends are in the action log) and stops it when the run stops.

The lines marked TODO are yours: real tools, the emulator's state for checks, and a faster reset if it has one.
The adapter SDK is documented in ``agentfixture.adapters.sdk`` and the guide in docs/WRITING_ADAPTERS.md.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from agentfixture.adapters.sdk import Adapter, ServiceError, tool_error
from agentfixture.sdk import State, ToolError, tool

_WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


class __CLS__(Adapter):
    """__TITLE__, served by its emulator. TODO: say what the agent can do here (models read this line)."""

    name = "__NAME__"
    # The emulator's image. Pin a version (a tag or a digest), never :latest, so runs stay reproducible.
    image = "__IMAGE__"
    # Port name -> the port the emulator listens on inside the container. Each is published on 127.0.0.1 only.
    container_ports = {"port": __PORT__}
    # With __CLS__(binary=__BINARY_EXAMPLE__) the emulator runs as a local program instead: these arguments
    # follow the command, and "{port}" becomes a free port. TODO: the flags your emulator's command takes.
    binary_args = ["--port", "{port}"]
    # Polled after the port opens, until it answers: a container's port opens before the program inside listens.
    ready_path = "__READY_PATH__"
    # TODO: what read_state() returns, for checks and reports: a name -> the API path that lists it,
    # e.g. {"stubs": "/__admin/mappings"}. Or override read_state() itself.
    state_paths: dict[str, str] = {}
    # Calls conformance makes (agentfixture.testkit). TODO: add your mutating tools, so it checks they restore.
    examples = [("api_get", {"path": "__READY_PATH__"})]

    def environ(self) -> dict[str, str]:
        """What agent code reads to find the emulator. The URL is the recording proxy's, so its requests are logged.
        TODO: add what the emulator's client libraries read (an endpoint variable, fake credentials)."""
        if not self.running:
            return {}
        return {"__ENV__": self.agent_url()}

    def read_state(self) -> dict[str, Any]:
        """The emulator's state, for checks (``run["__NAME__"].<name>``), reports and snapshots. Leave out ids and
        times that change from run to run, so two runs with the same seed compare equal."""
        out = {}
        for key, path in self.state_paths.items():
            resp = self.request("GET", path)
            if not resp.ok:
                raise ServiceError(f"__TITLE__ answered {resp.status} to GET {path}")
            out[key] = resp.json()
        return out

    def prepare(self) -> None:
        """Runs once the emulator answers, before the agent starts (and again after a reset).
        TODO: create what must exist and load seed data, with self.request(...)."""

    def reset_emulator(self) -> None:
        """Back to the state right after prepare(), for restore() and run.reset(). The default restarts the
        emulator, which works for any emulator but is as slow as a start.
        TODO: if __TITLE__ has a reset endpoint, call it instead, e.g.:
            self.request("POST", "/__admin/reset")
            self.prepare()
        """
        super().reset_emulator()

    # -- tools ---------------------------------------------------------------------------------------------------
    # TODO: replace these two generic tools with tools named after the emulator's real operations (list_..., get_...,
    # create_...), with typed arguments and docstrings the model can act on. Keep mutating=True on the ones that
    # change something: the default snapshots replay them.

    @tool
    def api_get(self, s: State, path: str, query: dict[str, str] | None = None) -> Any:
        """Read from __TITLE__: send GET to path (for example "/items") and return the answer (JSON or text)."""
        if not path.startswith("/"):
            raise ToolError("invalid_path", "path must start with /")
        return self._send("GET", path + ("?" + urllib.parse.urlencode(query) if query else ""))

    @tool(mutating=True)
    def api_send(self, s: State, path: str, body: dict[str, Any] | None = None, method: str = "POST") -> Any:
        """Change something in __TITLE__: send body as JSON to path with POST (or PUT, PATCH or DELETE) and return
        the answer."""
        method = method.upper()
        if method not in _WRITE_METHODS:
            raise ToolError("invalid_method", f"method must be one of {', '.join(_WRITE_METHODS)}")
        if not path.startswith("/"):
            raise ToolError("invalid_path", "path must start with /")
        return self._send(method, path, body)

    def _send(self, method: str, path: str, body: Any = None) -> Any:
        resp = self.request(method, path, json=body)  # straight to the emulator: logged as this tool call only
        if not resp.ok:
            raise tool_error(resp, f"{method} {path}")
        try:
            return resp.json()
        except ValueError:
            return resp.text


__all__ = ["__CLS__"]
'''

ADAPTER_STANDIN = '''"""A stand-in for __TITLE__'s API, for the unit tests (they run without Docker).

The fake docker CLI (agentfixture.testkit.fake_docker) starts it when the adapter runs ``docker run __IMAGE__``, on
the port the adapter published; the local-binary test starts it as the "binary". Usage: standin.py [--port] PORT.

TODO: make it answer the requests your tools and read_state() send, with the same paths and answers as the real
emulator (check them against it), and nothing more. The real-Docker test (test_docker.py) keeps it honest.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler

# serve() uses StandInServer, which skips the reverse DNS lookup http.server does at startup (it can stall for longer
# than the adapter's startup timeout on macOS CI runners).
from agentfixture.testkit.fake_docker import serve

ITEMS: list[dict] = []
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/items":
            with LOCK:
                self.send_json(200, list(ITEMS))
        elif path == "__READY_PATH__":
            self.send_json(200, {"status": "ok"})
        else:
            self.send_json(404, {"error": {"code": "not_found", "message": f"No route {path}"}})

    def do_POST(self):
        if self.path.split("?")[0] != "/items":
            return self.send_json(404, {"error": {"code": "not_found", "message": "No route"}})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.send_json(400, {"error": {"code": "invalid_json", "message": "The body isn't JSON"}})
        if not isinstance(body, dict) or not body.get("name"):
            return self.send_json(400, {"error": {"code": "invalid_request", "message": "name is required"}})
        with LOCK:
            item = {"name": body["name"], "position": len(ITEMS) + 1}
            ITEMS.append(item)
        self.send_json(201, item)

    def send_json(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    serve(Handler, int(sys.argv[-1]))
'''

ADAPTER_TEST = '''"""Unit tests. They run without Docker: a stand-in docker CLI (agentfixture.testkit.fake_docker) answers
``docker run`` by starting standin.py, a small server that acts like __TITLE__'s API, on the published port."""

import json
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from agentfixture import Env
from agentfixture.sdk import ToolError
from agentfixture.testkit import conformance
from agentfixture.testkit.fake_docker import fake_docker

from agentfixture___NAME__ import __CLS__

STANDIN = [sys.executable, str(Path(__file__).with_name("standin.py"))]
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through an HTTP(S)_PROXY


def eventually(check, timeout=5.0):
    """A recording proxy logs a request just after it sends the response, so give it a moment."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


class WithItems(__CLS__):
    """The adapter, reading the stand-in's items as its state. TODO: drop it once __CLS__ has real state."""

    state_paths = {"items": "/items"}
    examples = [*__CLS__.examples, ("api_send", {"path": "/items", "body": {"name": "first"}})]


@pytest.fixture
def docker(tmp_path):
    fake = fake_docker(tmp_path, servers={__CLS__.image: [*STANDIN, "{port}"]})
    yield fake
    fake.stop_all()


def test_conformance(docker):
    assert conformance(__CLS__(docker=str(docker.path))).ok
    assert conformance(WithItems(docker=str(docker.path))).ok


def test_tools_state_and_snapshots(docker):
    with Env.builder("test").with_(WithItems(docker=str(docker.path))).build().run() as run:
        assert run.call("__NAME___api_get", {"path": "/items"}) == []
        run.call("__NAME___api_send", {"path": "/items", "body": {"name": "a"}})
        assert run["__NAME__"].items.where(name="a").count() == 1
        with pytest.raises(ToolError, match="invalid_request"):
            run.call("__NAME___api_send", {"path": "/items", "body": {}})
        comp = run.components["__NAME__"]
        snap = comp.snapshot()
        run.call("__NAME___api_send", {"path": "/items", "body": {"name": "b"}})
        comp.restore(snap)
        assert [i["name"] for i in run["__NAME__"].items] == ["a"]
        run.reset()  # back to the start of the run
        assert run["__NAME__"].items.count() == 0
        run.call("__NAME___api_send", {"path": "/items", "body": {"name": "kept"}})
    assert run["__NAME__"].items.count() == 1  # the final state stays readable after the run stops
    assert run.actions.where(component="__NAME__", op="api_send", mutating=True).count() == 1  # since the reset


def test_agent_code_reaches_the_emulator_and_is_logged(docker):
    with Env.builder("test").with_(WithItems(docker=str(docker.path))).build().run() as run:
        url = run.environ()["__ENV__"]
        req = urllib.request.Request(url + "/items", data=json.dumps({"name": "direct"}).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        with _OPENER.open(req, timeout=10) as r:
            assert r.status == 201
        assert eventually(lambda: run.direct.where(operation="POST /items", status=201).count() == 1)
        assert run["__NAME__"].items.where(name="direct").exists()
        run.call("__NAME___api_get", {"path": "/items"})
        assert run.direct.count() == 1  # the adapter's own requests aren't direct calls


def test_container_is_started_and_removed(docker):
    with Env.builder("test").with_(__CLS__(docker=str(docker.path))).build().run() as run:
        assert run.components["__NAME__"].mode == "emulator"
        assert docker.running()
    [started] = docker.runs()
    assert started["image"] == __CLS__.image and __PORT__ in started["ports"]
    assert docker.running() == []


def test_record_off_hands_out_the_emulator_itself(docker):
    with Env.builder("test").with_(__CLS__(docker=str(docker.path), record=False)).build().run() as run:
        comp = run.components["__NAME__"]
        assert run.environ()["__ENV__"] == comp.url()


def test_local_binary_mode():
    with Env.builder("test").with_(WithItems(binary=STANDIN)).build().run() as run:
        run.call("__NAME___api_send", {"path": "/items", "body": {"name": "local"}})
        assert run["__NAME__"].items.count() == 1


def test_outside_a_run():
    adapter = __CLS__()
    assert adapter.environ() == {} and adapter.dump() == {}
    with pytest.raises(RuntimeError, match="isn't running"):
        adapter.url()
'''

ADAPTER_DOCKER_TEST = '''"""Against the real __IMAGE__ container. Skipped when Docker isn't running; run it in CI, where it is
(GitHub's ubuntu-latest runners have Docker)."""

import subprocess
import time
import urllib.error
import urllib.request

import pytest

from agentfixture import Env
from agentfixture.adapters.sdk import docker_available
from agentfixture.sdk import ToolError
from agentfixture.testkit import conformance

from agentfixture___NAME__ import __CLS__

pytestmark = pytest.mark.skipif(not docker_available(), reason="needs a running Docker daemon")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through an HTTP(S)_PROXY


def eventually(check, timeout=5.0):
    """A recording proxy logs a request just after it sends the response, so give it a moment."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def _answers(url):
    try:
        with _OPENER.open(url, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:  # an HTTP error is still an answer
        return e.code


def test_real_emulator():
    with Env.builder("test").with_(__CLS__()).deny_egress().build().run() as run:
        comp = run.components["__NAME__"]
        container = comp.service.name
        url = run.environ()["__ENV__"]
        assert _answers(url + "__READY_PATH__")
        assert eventually(lambda: run.direct.count() == 1)  # agent code's request went through the recording proxy
        try:
            run.call("__NAME___api_get", {"path": "__READY_PATH__"})
        except ToolError:
            pass
        assert run.actions.where(component="__NAME__", op="api_get").count() == 1
        # TODO: call your real tools here and check the emulator's state: run["__NAME__"]....
        snap = comp.snapshot()
        comp.restore(snap)  # with the default reset this restarts the container; agent code's URL keeps working
        assert run.environ()["__ENV__"] == url and _answers(url + "__READY_PATH__")
        assert not run.blocked
    r = subprocess.run(["docker", "ps", "-q", "--filter", f"name={container}"], capture_output=True, text=True)
    assert r.stdout.strip() == ""  # the container was removed


def test_conformance_against_the_real_emulator():
    assert conformance(__CLS__()).ok
'''

ADAPTER_README = '''# agentfixture-__NAME_DASH__

__TITLE__ for [agentfixture](https://github.com/kaykumar/agentfixture): an adapter that gives every agent run its own
__TITLE__ emulator (`__IMAGE__`), so you can test AI agents without touching the real service.

```python
from agentfixture import Env
from agentfixture___NAME__ import __CLS__

env = Env.builder("my-test").with_(__CLS__()).deny_egress().build()
with env.run() as run:
    # hand this to your agent's code: it reaches the emulator, through a recording proxy
    url = run.environ()["__ENV__"]
    run.call("__NAME___api_get", {"path": "__READY_PATH__"})
    # what agent code sent straight to the emulator
    print(run.direct.count())
```

## How it runs

- Each run starts a `__IMAGE__` container, with port __PORT__ published on 127.0.0.1 only, and removes it when the run
  stops. `__CLS__(binary=__BINARY_EXAMPLE__)` runs a local program instead.
- `run.environ()` gives agent code `__ENV__`, the address of a recording proxy in front of the emulator, so the
  requests it sends are in the action log (`run.direct`). `__CLS__(record=False)` hands out the emulator's own address.
- Snapshots (`run.reset()`) restart the emulator and replay the tools' changes, unless you give `reset_emulator()` a
  faster way.
- After the run stops, `run["__NAME__"]` still shows the final state, for checks and reports.

## Next steps

1. Replace the generic `api_get` / `api_send` tools with tools named after __TITLE__'s real operations.
2. Return the emulator's state from `read_state()` (or fill in `state_paths`), and add your mutating tools to
   `examples`, so conformance checks they restore.
3. Make `tests/standin.py` answer what your tools send, the way the real emulator does.
4. Run the real-Docker test (`tests/test_docker.py`) where Docker runs, in CI too.

Everything left to do is marked `TODO`. The guide: [Writing an adapter](https://github.com/kaykumar/agentfixture/blob/main/docs/WRITING_ADAPTERS.md).

## Develop

```bash
pip install -e '.[dev]'
pytest                        # the unit tests need no Docker; tests/test_docker.py runs when Docker does
```
'''


def new_adapter(name: str, where: Path, *, image: str, port: int, ready_path: str = "/",
                binary: str | None = None) -> Path:
    """Create ``agentfixture-<name>/``: an adapter package for an HTTP emulator, built on ``agentfixture.adapters.sdk``,
    with a stand-in server, unit tests that need no Docker, a real-Docker test, and a README."""
    from . import __version__

    name = name.strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", name):
        raise ValueError("Name must start with a letter and use only letters, digits and underscores (2-31 chars)")
    image = (image or "").strip()
    if not image or any(c.isspace() for c in image) or image.startswith("-"):
        raise ValueError("--image must be a Docker image, such as wiremock/wiremock:3.9.1")
    if not 0 < int(port) < 65536:
        raise ValueError("--port must be the emulator's port inside the container (1-65535)")
    if not ready_path.startswith("/") or any(c.isspace() or c in "\"'\\" for c in ready_path):
        raise ValueError("--ready-path must be a URL path, such as /health")
    if binary is not None and (not binary.strip() or any(c in "\"'\\" for c in binary)):
        raise ValueError("--binary must be a command, such as wiremock")
    name_dash = name.replace("_", "-")
    root = where / f"agentfixture-{name_dash}"
    if root.exists():
        raise FileExistsError(f"{root} already exists")
    tokens = {
        "__NAME_DASH__": name_dash,
        "__NAME__": name,
        "__CLS__": "".join(p.capitalize() for p in name.split("_")),
        "__TITLE__": name.replace("_", " ").title(),
        "__IMAGE__": image,
        "__PORT__": str(int(port)),
        "__READY_PATH__": ready_path,
        "__ENV__": f"{name.upper()}_URL",
        "__BINARY_EXAMPLE__": f'"{binary.strip()}"' if binary else '"<command>"',
        "__AF_VERSION__": __version__,
    }

    def render(template: str) -> str:
        for token, value in tokens.items():
            template = template.replace(token, value)
        return template

    files = {
        "pyproject.toml": ADAPTER_PYPROJECT,
        f"src/agentfixture_{name}/__init__.py": ADAPTER_INIT,
        "tests/standin.py": ADAPTER_STANDIN,
        "tests/test_adapter.py": ADAPTER_TEST,
        "tests/test_docker.py": ADAPTER_DOCKER_TEST,
        "README.md": ADAPTER_README,
    }
    for rel, template in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render(template), encoding="utf-8")
    return root
