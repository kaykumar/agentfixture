"""Tool parity: check that a component's tools match a reference (a real server's ``tools/list``).

The model decides what to do from tool names, descriptions and input schemas, so a virtual component whose
tools differ from the real server's makes the agent behave differently in tests than in production::

    from agentfixture.parity import assert_parity

    def test_matches_the_captured_server():
        assert_parity(my_flavour, "tests/slack.tools.json", exposed=True)

From the command line: ``agentfixture parity module:attr --against tools.json`` (or ``--against-command``).
``capture_tools()`` / ``agentfixture capture`` save a live MCP server's ``tools/list`` (needs the ``mcp`` extra).
"""

from __future__ import annotations

import inspect
import json
import os
import shlex
import tempfile
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .sdk.component import Component
from .sdk.flavour import from_mcp_schema
from .spec import ToolSpec

# -- comparing ------------------------------------------------------------------------------------------


@dataclass
class ParityReport:
    """The differences between a component's tools and a reference list of tools."""

    component: str
    reference: str
    missing: list[str] = field(default_factory=list)  # in the reference, not offered by the component
    extra: list[str] = field(default_factory=list)  # offered by the component, not in the reference
    changed: dict[str, list[str]] = field(default_factory=dict)  # tool -> what differs
    matched: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.missing or self.extra or self.changed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "reference": self.reference,
            "ok": self.ok,
            "missing": self.missing,
            "extra": self.extra,
            "changed": self.changed,
            "matched": self.matched,
            "hints": self.hints,
        }

    def __str__(self) -> str:
        total = len(self.matched) + len(self.changed) + len(self.missing)
        counts = f"{len(self.matched)} of {total} reference tools match"
        head = f"parity: {self.component} vs {self.reference}: {'OK' if self.ok else 'DRIFT'} ({counts})"
        lines = [head]
        if self.missing:
            lines.append("  missing (in the reference, not here):")
            lines += [f"    - {n}" for n in self.missing]
        if self.extra:
            lines.append("  extra (here, not in the reference):")
            lines += [f"    + {n}" for n in self.extra]
        if self.changed:
            lines.append("  changed:")
            for n, problems in self.changed.items():
                lines.append(f"    ~ {n}")
                lines += [f"        {p}" for p in problems]
        lines += [f"  hint: {h}" for h in self.hints]
        return "\n".join(lines)


def _specs(obj: Any) -> list[ToolSpec]:
    if isinstance(obj, Component) or (hasattr(obj, "tools") and callable(obj.tools)):
        return list(obj.tools())
    return from_mcp_schema(obj)


def _label(obj: Any) -> str:
    if isinstance(obj, (str, os.PathLike)):
        return str(obj)
    if isinstance(obj, Component):
        return obj.name
    return "reference"


def compare(actual: Any, reference: Any, *, prefix: str = "", component: str | None = None,
            reference_name: str | None = None) -> ParityReport:
    """Diff two tool lists: names, descriptions (verbatim) and input schemas (properties, types, required...).

    Each side is a component or anything ``from_mcp_schema`` accepts (a path, a ``tools/list`` dict, a list).
    ``prefix`` is put in front of the ``actual`` tool names before comparing.
    """
    mine = {prefix + t.name: t for t in _specs(actual)}
    ref = {t.name: t for t in _specs(reference)}
    report = ParityReport(component or _label(actual), reference_name or _label(reference))
    report.missing = [n for n in ref if n not in mine]
    report.extra = [n for n in mine if n not in ref]
    for n, r in ref.items():
        if n not in mine:
            continue
        problems = diff_tool(mine[n], r)
        if problems:
            report.changed[n] = problems
        else:
            report.matched.append(n)
    if isinstance(actual, Component) and not prefix and any(f"{actual.name}_{n}" in ref for n in report.extra):
        report.hints.append(
            f"the reference names start with '{actual.name}_', as the run exposes them; "
            "compare with exposed=True (--exposed on the command line)"
        )
    return report


def parity(component: Any, reference: Any, *, exposed: bool = False) -> ParityReport:
    """Compare ``component``'s tools with ``reference``.

    With ``exposed=True`` the component's tool names are compared as the run exposes them,
    ``<component>_<tool>``: use it when the vendor's names start with the vendor name.
    """
    prefix = f"{component.name}_" if exposed else ""
    return compare(component, reference, prefix=prefix)


def assert_parity(component: Any, reference: Any, *, exposed: bool = False) -> ParityReport:
    """Like ``parity()``, but raise ``AssertionError`` with a readable report when anything differs."""
    report = parity(component, reference, exposed=exposed)
    if not report.ok:
        raise AssertionError(str(report))
    return report


def _short(text: Any, n: int = 100) -> str:
    if text is None:
        return "(none)"
    s = text if isinstance(text, str) else json.dumps(text)
    return json.dumps(s if len(s) <= n else s[: n - 3] + "...")


def diff_tool(mine: ToolSpec, ref: ToolSpec) -> list[str]:
    problems = []
    if mine.description != ref.description:
        problems.append(f"description differs: here {_short(mine.description)}, reference {_short(ref.description)}")
    problems += diff_schema(mine.input_schema, ref.input_schema)
    return problems


def diff_schema(mine: dict[str, Any], ref: dict[str, Any], path: str = "input") -> list[str]:
    """Differences between two JSON schemas in what models read: types, properties, required, enums, items."""
    out: list[str] = []
    _diff(mine, ref, path, mine, ref, out)
    return out


def _resolve(node: Any, root: dict[str, Any]) -> Any:
    seen = 0
    while isinstance(node, dict) and isinstance(node.get("$ref"), str) and seen < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return node
        target: Any = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        seen += 1
    return node


def _types(node: Any, root: dict[str, Any]) -> frozenset[str]:
    node = _resolve(node, root)
    if not isinstance(node, dict):
        return frozenset()
    t = node.get("type")
    if isinstance(t, str):
        return frozenset([t])
    if isinstance(t, list):
        return frozenset(str(x) for x in t)
    found: set[str] = set()
    for key in ("anyOf", "oneOf"):
        for sub in node.get(key, []) or []:
            found |= _types(sub, root)
    return frozenset(found)


def _fmt_types(ts: frozenset[str]) -> str:
    return " | ".join(sorted(ts)) or "any"


def _diff(a: Any, b: Any, path: str, ra: dict[str, Any], rb: dict[str, Any], out: list[str]) -> None:
    a, b = _resolve(a, ra), _resolve(b, rb)
    if not isinstance(a, dict) or not isinstance(b, dict):
        return
    ta, tb = _types(a, ra), _types(b, rb)
    if ta != tb:
        out.append(f"{path}: type is {_fmt_types(ta)} here, {_fmt_types(tb)} in the reference")
    if a.get("description") != b.get("description"):
        out.append(f"{path}: description differs: here {_short(a.get('description'))}, "
                   f"reference {_short(b.get('description'))}")
    if a.get("enum") != b.get("enum"):
        out.append(f"{path}: allowed values are {a.get('enum')} here, {b.get('enum')} in the reference")
    pa, pb = a.get("properties") or {}, b.get("properties") or {}
    for k in pb:
        if k not in pa:
            out.append(f"{path}.{k}: missing (the reference has this argument)")
    for k in pa:
        if k not in pb:
            out.append(f"{path}.{k}: extra (not in the reference)")
    req_a, req_b = set(a.get("required") or []), set(b.get("required") or [])
    if pa and pb:  # an argument only one side has is already reported above
        req_a, req_b = req_a & set(pb), req_b & set(pa)
    for k in sorted(req_b - req_a):
        out.append(f"{path}.{k}: required in the reference, optional here")
    for k in sorted(req_a - req_b):
        out.append(f"{path}.{k}: required here, optional in the reference")
    for k in pa:
        if k in pb:
            _diff(pa[k], pb[k], f"{path}.{k}", ra, rb, out)
    if "items" in a or "items" in b:
        _diff(a.get("items") or {}, b.get("items") or {}, f"{path}[]", ra, rb, out)


# -- capturing from a live MCP server ----------------------------------------------------------------


class MCPNotInstalled(ImportError):
    """Raised when capturing needs the optional ``mcp`` package."""


def _mcp() -> Any:
    try:
        import mcp  # noqa: F401
        from mcp import ClientSession
    except ImportError as e:
        raise MCPNotInstalled("Capturing tools needs the 'mcp' extra: pip install 'agentfixture[mcp]'") from e
    return ClientSession


def _dump(obj: Any) -> dict[str, Any]:
    return obj.model_dump(by_alias=True, exclude_none=True, mode="json")


async def _list_tools(session: Any) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    cursor = None
    takes_params = "params" in inspect.signature(session.list_tools).parameters
    for _ in range(1000):
        if cursor is None:
            res = await session.list_tools()
        elif takes_params:
            import mcp.types as types

            res = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
        else:  # pragma: no cover - mcp releases before PaginatedRequestParams
            res = await session.list_tools(cursor=cursor)
        page = _dump(res)
        for t in page.get("tools", []):
            tools.append({k: t[k] for k in ("name", "description", "inputSchema") if k in t})
        cursor = page.get("nextCursor")
        if not cursor:
            break
    return tools


def _http_client(url: str) -> Any:
    import mcp.client.streamable_http as http

    fn = getattr(http, "streamable_http_client", None) or http.streamablehttp_client
    return fn(url)


async def _capture(command: str | None, url: str | None, errlog: Any) -> dict[str, Any]:
    ClientSession = _mcp()
    if command:
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        argv = shlex.split(command)
        if not argv:
            raise ValueError("The server command is empty")
        transport = stdio_client(StdioServerParameters(command=argv[0], args=argv[1:], env=dict(os.environ)),
                                 errlog=errlog)
    else:
        transport = _http_client(str(url))
    async with transport as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            init = _dump(await session.initialize())
            tools = await _list_tools(session)
    info = init.get("serverInfo", {})
    return {
        "captured_from": {"server": info.get("name"), "version": info.get("version"),
                          "date": date.today().isoformat()},
        "tools": tools,
    }


def capture_tools(command: str | None = None, *, url: str | None = None) -> dict[str, Any]:
    """Start an MCP server (``command``, over stdio) or connect to one (``url``, streamable HTTP) and return
    its ``tools/list`` as ``{"captured_from": {...}, "tools": [{name, description, inputSchema}]}``."""
    if bool(command) == bool(url):
        raise ValueError("Give exactly one of command or url")
    _mcp()
    import anyio

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errlog:
        try:
            return anyio.run(_capture, command, url, errlog)
        except Exception as e:
            errlog.seek(0)
            tail = errlog.read()[-2000:].strip()
            raise CaptureError(f"Couldn't get the tool list: {_reason(e)}" + (f"\nServer output:\n{tail}" if tail else "")) from e


class CaptureError(RuntimeError):
    """The MCP server couldn't be started or didn't answer ``tools/list``."""


def _reason(e: BaseException) -> str:
    inner = getattr(e, "exceptions", None)
    if inner:  # an ExceptionGroup from anyio's task group
        return "; ".join(_reason(x) for x in inner)
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
