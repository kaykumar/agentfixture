"""A component that forwards tool calls to a real MCP server (``sandbox`` and ``real`` modes).

    from agentfixture.remote import Remote

    stripe = Remote("payments", command=["npx", "-y", "@stripe/mcp", "--tools=all"],
                    env={"STRIPE_SECRET_KEY": "${STRIPE_TEST_KEY}"}, mode="sandbox")

At provision time ``Remote`` starts (or connects to) the server, lists its tools and offers them as its
own: names, descriptions and input schemas are kept exactly as the server gives them, and the run
exposes them as ``<component>_<tool>`` like any other component. Every call is forwarded, written to
the run's action log, and an error result from the server becomes a ``ToolError``.

The MCP client is async; it runs on a background thread (an anyio blocking portal), so the run's
synchronous API works unchanged. ``stop()`` closes the session and the server process.

Vendor servers often prefix their tools (``slack_post_message``). ``strip_prefix="slack_"`` (or an explicit
``rename={"slack_post_message": "post_message"}``) gives them the names the virtual component uses, so a
component called ``slack`` exposes ``slack_post_message`` in every profile.

What a remote can't do: snapshot and restore. ``snapshot()`` is a no-op that returns a marker, and
``restore()`` (used by ``run.reset()``) can't undo changes made on a real service. In ``sandbox`` mode
you can give a ``reset`` hook (tool calls or a function) that cleans the sandbox up between trials;
without one, ``restore()`` warns and logs that the state was not restored. Reset hooks never run in
``real`` mode.

Works with the ``mcp`` Python SDK 1.x and 2.x.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import warnings
from contextlib import AsyncExitStack
from typing import Any, Callable, Iterable, Mapping

from pydantic_core import to_jsonable_python

from .sdk.component import Component, ToolError
from .spec import ToolSpec, ViewSpec

REMOTE_MODES = ("sandbox", "real", "emulator")

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class RemoteError(RuntimeError):
    """The remote MCP server couldn't be started, reached or listed."""


class RemoteStateWarning(RuntimeWarning):
    """A remote component was asked to restore state it can't restore."""


def referenced_vars(value: Any) -> list[str]:
    """Names of the ``${VAR}`` references inside a string, list or dict (in order, without repeats)."""
    found: list[str] = []
    if isinstance(value, str):
        for m in _VAR_RE.finditer(value):
            if m.group(1) not in found:
                found.append(m.group(1))
    elif isinstance(value, Mapping):
        for v in value.values():
            found.extend(n for n in referenced_vars(v) if n not in found)
    elif isinstance(value, (list, tuple)):
        for v in value:
            found.extend(n for n in referenced_vars(v) if n not in found)
    return found


def expand(value: Any, environ: Mapping[str, str] | None = None, *, where: str = "") -> Any:
    """Replace ``${VAR}`` and ``${VAR:-default}`` in strings (recursively in lists and dicts).

    A variable that isn't set and has no default raises ``RemoteError`` naming it (never its value).
    """
    env = os.environ if environ is None else environ
    if isinstance(value, str):
        def sub(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            if name in env:
                return env[name]
            if default is not None:
                return default
            raise RemoteError(f"Environment variable {name} is not set" + (f" (needed by {where})" if where else ""))

        return _VAR_RE.sub(sub, value)
    if isinstance(value, Mapping):
        return {k: expand(v, env, where=where) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [expand(v, env, where=where) for v in value]
    return value


def _get(obj: Any, *names: str) -> Any:
    for n in names:
        if isinstance(obj, Mapping):
            if n in obj:
                return obj[n]
        elif hasattr(obj, n):
            return getattr(obj, n)
    return None


def _dump(obj: Any) -> dict[str, Any]:
    """An MCP SDK object as camelCase JSON, the same shape for mcp 1.x and 2.x."""
    if isinstance(obj, Mapping):
        return dict(obj)
    return obj.model_dump(by_alias=True, exclude_none=True, mode="json")


def _decode_text(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _content_value(result: dict[str, Any]) -> Any:
    """Turn a CallToolResult (as camelCase JSON) into what ``run.call()`` returns."""
    structured = result.get("structuredContent")
    if structured is not None:
        return structured
    items = result.get("content") or []
    values = [_decode_text(i.get("text", "")) if i.get("type") == "text" else i for i in items]
    if not values:
        return None
    return values[0] if len(values) == 1 else values


def _error_from(result: dict[str, Any]) -> ToolError:
    value = _content_value(result)
    if isinstance(value, dict) and isinstance(value.get("error"), str):
        err = ToolError(value["error"], value.get("message"))
        if isinstance(value.get("details"), dict):
            err.details = value["details"]
        return err
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return ToolError("remote_error", text or "the remote MCP server returned an error")


class Remote(Component):
    """Proxy to a real MCP server, started with ``command`` (stdio) or reached at ``url`` (streamable HTTP).

    ``env``, ``headers``, ``url`` and ``command`` may contain ``${VAR}`` references; they are expanded
    from the process environment at provision time, so a profile that doesn't use this component never
    needs its credentials. The server process gets only a minimal environment (PATH, HOME...) plus
    ``env``; nothing else from your shell leaks into it.

    ``tools`` overrides tool metadata by tool name (``{"create_refund": {"mutating": True, "risk": "money"}}``).
    Without an override, metadata comes from ``defaults`` (usually the matching virtual component's
    tools, by name), then from MCP annotations: a tool is mutating unless it is annotated
    ``readOnlyHint: true``, and it has risk ``"destructive"`` if annotated ``destructiveHint: true``.
    ``hide`` lists tool names or glob patterns that the agent should not see at all.

    ``strip_prefix`` removes a prefix from the server's tool names, and ``rename`` maps a server tool name
    to the name to expose (``rename`` wins). ``tools``, ``hide`` and ``defaults`` match either name.

    ``reset`` cleans up a sandbox when the run resets: a list of tool calls
    (``[{"tool": "delete_test_records", "args": {...}}]``, using the exposed names) or a function
    ``fn(component)``. It's refused in ``real`` mode, so cleanup can never run against production.
    """

    view_kind = "table"

    def __init__(
        self,
        name: str,
        *,
        command: Iterable[str] | None = None,
        url: str | None = None,
        env: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        cwd: str | None = None,
        mode: str = "sandbox",
        tools: Mapping[str, Mapping[str, Any]] | None = None,
        hide: Iterable[str] = (),
        defaults: Iterable[ToolSpec] | None = None,
        timeout: float = 60.0,
        summary: str | None = None,
        strip_prefix: str | None = None,
        rename: Mapping[str, str] | None = None,
        reset: Iterable[Mapping[str, Any]] | Callable[["Remote"], Any] | None = None,
    ):
        if (command is None) == (url is None):
            raise ValueError("Remote needs exactly one of command=[...] (stdio) or url=... (streamable HTTP)")
        if mode not in REMOTE_MODES:
            raise ValueError(f"Remote mode must be one of {', '.join(REMOTE_MODES)}, not {mode!r}")
        command = list(command) if command is not None else None
        if command is not None and not command:
            raise ValueError("command must not be empty")
        if reset is not None and mode == "real":
            raise ValueError(
                f"Component {name!r}: reset hooks aren't allowed in real mode, so cleanup can never run against "
                "production. Use them in sandbox mode."
            )
        if reset is not None and not callable(reset):
            reset = [dict(step) for step in reset]
            for step in reset:
                if not isinstance(step.get("tool"), str) or not isinstance(step.get("args", {}), Mapping):
                    raise ValueError(f"Component {name!r}: each reset step needs tool: <name> and optional args: {{...}}")
        super().__init__(name, summary=summary or f"{mode} MCP server")
        self.mode = mode
        self.command = command
        self.url = url
        self.env = dict(env or {})
        self.headers = dict(headers or {})
        self.cwd = cwd
        self.overrides = {k: dict(v) for k, v in (tools or {}).items()}
        self.hide = list(hide)
        self.defaults = {t.name: t for t in (defaults or ())}
        self.timeout = float(timeout)
        self.strip_prefix = strip_prefix or None
        self.rename = dict(rename or {})
        self.reset_hook = reset
        self._specs: dict[str, ToolSpec] = {}
        self._vendor: dict[str, str] = {}  # exposed tool name -> the server's name
        self._portal_cm: Any = None
        self._portal: Any = None
        self._session: Any = None
        self._closed: Any = None
        self._main: Any = None

    # -- config ------------------------------------------------------------
    @property
    def credential_vars(self) -> list[str]:
        """Environment variables this component reads through ``${VAR}`` references.

        A profile that runs this component in ``sandbox`` or ``real`` mode allows these variables
        past the production-credential tripwire; all other variables are still checked.
        """
        return referenced_vars([self.command or [], self.url or "", self.env, self.headers])

    def connection(self, *, expand_vars: bool = True) -> dict[str, Any]:
        """How an MCP client connects to the server, in the shape Claude Code and the Agent SDKs use.

        ``{"type": "stdio", "command": ..., "args": [...], "env": {...}}`` or
        ``{"type": "http", "url": ..., "headers": {...}}``. With ``expand_vars`` (default) the
        ``${VAR}`` references are filled in, so the result may contain secrets: don't write it to disk.
        """
        def x(v: Any) -> Any:
            return expand(v, where=f"component {self.name!r}") if expand_vars else v

        if self.command is not None:
            cmd = x(self.command)
            out: dict[str, Any] = {"type": "stdio", "command": cmd[0], "args": cmd[1:]}
            if self.env:
                out["env"] = x(self.env)
            if self.cwd:
                out["cwd"] = self.cwd
            return out
        out = {"type": "http", "url": x(self.url)}
        if self.headers:
            out["headers"] = x(self.headers)
        return out

    def __deepcopy__(self, memo: dict[int, Any]) -> "Remote":
        # Runs deep-copy their components; a copy is a fresh, unconnected proxy with the same config.
        return Remote(
            self.name, command=self.command, url=self.url, env=self.env, headers=self.headers, cwd=self.cwd,
            mode=self.mode, tools=self.overrides, hide=self.hide, defaults=self.defaults.values(),
            timeout=self.timeout, summary=self.summary, strip_prefix=self.strip_prefix, rename=self.rename,
            reset=self.reset_hook,
        )

    # -- lifecycle -----------------------------------------------------------
    def provision(self, ctx: Any) -> None:
        from anyio.from_thread import start_blocking_portal

        self._ctx = ctx
        conn = self.connection()
        self._portal_cm = start_blocking_portal()
        self._portal = self._portal_cm.__enter__()
        try:
            self._main, raw_tools = self._portal.start_task(self._serve, conn)
        except BaseException as e:
            self._close_portal()
            if isinstance(e, RemoteError):
                raise
            where = " ".join([conn["command"], *conn["args"]]) if conn["type"] == "stdio" else conn["url"]
            raise RemoteError(f"Couldn't start the MCP server for component {self.name!r} ({where}): {e!r}") from e
        self._specs, self._vendor = {}, {}
        for raw in raw_tools:
            vendor = _dump(raw)["name"]
            spec = self._spec(raw)
            if any(fnmatch.fnmatchcase(n, pat) for pat in self.hide for n in {spec.name, vendor}):
                continue
            if spec.name in self._specs:
                self.stop()
                raise RemoteError(
                    f"Component {self.name!r}: two server tools ({self._vendor[spec.name]!r} and {vendor!r}) would both "
                    f"be called {spec.name!r}; adjust strip_prefix/rename or hide one"
                )
            self._specs[spec.name] = spec
            self._vendor[spec.name] = vendor

    def exposed_name(self, vendor: str) -> str:
        """The name a server tool is exposed under, after ``rename`` and ``strip_prefix``."""
        if vendor in self.rename:
            return self.rename[vendor]
        p = self.strip_prefix
        if p and vendor.startswith(p) and len(vendor) > len(p):
            return vendor[len(p):]
        return vendor

    async def _serve(self, conn: dict[str, Any], *, task_status: Any) -> None:
        import anyio
        from mcp import ClientSession

        self._closed = anyio.Event()
        async with AsyncExitStack() as stack:
            read, write = await self._open(conn, stack)
            session = await stack.enter_async_context(ClientSession(read, write))
            with anyio.fail_after(self.timeout):  # only around awaits: transports hold task groups
                await session.initialize()
                tools = await _list_all_tools(session)
            self._session = session
            task_status.started(tools)
            await self._closed.wait()

    async def _open(self, conn: dict[str, Any], stack: AsyncExitStack) -> tuple[Any, Any]:
        """Open the transport; returns the (read, write) streams for a ClientSession."""
        if conn["type"] == "stdio":
            from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

            params = StdioServerParameters(
                command=conn["command"], args=conn["args"], env={**get_default_environment(), **conn.get("env", {})},
                cwd=conn.get("cwd"),
            )
            streams = await stack.enter_async_context(stdio_client(params))
        else:
            from mcp.client import streamable_http as sh

            headers = conn.get("headers") or None
            if hasattr(sh, "streamable_http_client"):
                http = await stack.enter_async_context(sh.create_mcp_http_client(headers=headers))
                streams = await stack.enter_async_context(sh.streamable_http_client(conn["url"], http_client=http))
            else:  # pragma: no cover - mcp 1.8 to 1.2x
                streams = await stack.enter_async_context(sh.streamablehttp_client(conn["url"], headers=headers))
        return streams[0], streams[1]  # 1.x HTTP also yields a session-id getter

    def stop(self) -> None:
        """Close the MCP session and stop the server process. The action log stays readable."""
        if self._portal is None:
            return
        try:
            if self._closed is not None:
                self._portal.call(self._closed.set)
            if self._main is not None:
                self._main.result(timeout=self.timeout)
        except Exception as e:  # closing a broken connection shouldn't break run.stop()
            warnings.warn(f"Remote {self.name!r} didn't close cleanly: {e!r}", stacklevel=2)
        finally:
            self._close_portal()

    def _close_portal(self) -> None:
        cm, self._portal_cm, self._portal = self._portal_cm, None, None
        self._session = self._closed = self._main = None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception as e:
                warnings.warn(f"Remote {self.name!r}: background thread didn't stop cleanly: {e!r}", stacklevel=2)

    def teardown(self) -> None:
        self.stop()

    # -- tools ---------------------------------------------------------------
    def _spec(self, raw: Any) -> ToolSpec:
        d = _dump(raw)
        vendor = d["name"]
        name = self.exposed_name(vendor)
        ann = d.get("annotations") or {}
        base = self.defaults.get(name) or self.defaults.get(vendor)
        over = self.overrides.get(name) or self.overrides.get(vendor) or {}
        if "mutating" in over:
            mutating = bool(over["mutating"])
        elif base is not None:
            mutating = base.mutating
        else:
            mutating = ann.get("readOnlyHint") is not True
        if "risk" in over:
            risk = over["risk"]
        elif base is not None and base.risk is not None:
            risk = base.risk
        else:
            risk = "destructive" if ann.get("destructiveHint") is True and mutating else None
        return ToolSpec(
            name=name,
            description=d.get("description") or "",
            input_schema=d.get("inputSchema") or {"type": "object", "properties": {}},
            mutating=mutating,
            risk=risk,
        )

    def tools(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def tool_names(self) -> list[str]:
        return list(self._specs)

    def call(self, tool: str, args: dict[str, Any] | None = None, actor: str = "agent") -> Any:
        if self._portal is None or self._session is None:
            raise RuntimeError(f"Component {self.name!r} isn't running; use it inside env.run()")
        raw = dict(args or {})
        spec = self._specs.get(tool)
        if spec is None:
            err = ToolError("unknown_tool", f"{self.name} has no tool {tool!r}. Tools: {', '.join(self._specs)}")
            self._record(tool, raw, None, err, False, actor)
            raise err
        try:
            vendor = self._vendor.get(tool, tool)
            result = _dump(self._portal.call(self._call, vendor, to_jsonable_python(raw)))
        except Exception as e:
            err = ToolError("remote_unavailable", f"The {self.mode} MCP server for {self.name!r} failed: {e!r}")
            self._record(tool, raw, None, err, spec.mutating, actor)
            raise err from None
        if result.get("isError"):
            err = _error_from(result)
            self._record(tool, raw, None, err, spec.mutating, actor)
            raise err
        out = to_jsonable_python(_content_value(result))
        self._record(tool, raw, out, None, spec.mutating, actor)
        return out

    async def _call(self, tool: str, args: dict[str, Any]) -> Any:
        import anyio

        with anyio.fail_after(self.timeout):
            return await self._session.call_tool(tool, args)

    # -- state: not ours to snapshot ------------------------------------------
    def snapshot(self) -> str:
        """A no-op: the state lives on the remote service. Returns a marker for ``restore()``."""
        self._snap_n += 1
        return f"{self.name}-remote-s{self._snap_n}"

    def restore(self, snapshot_id: str) -> None:
        """Run the ``reset`` hook if there is one; otherwise warn and log ``state_not_restored``.

        agentfixture can't undo changes on a real service by itself. A sandbox ``reset`` hook does the cleanup
        you describe (and it's logged as ``state_reset``); if it fails, or there is none, the run carries on
        with a ``RemoteStateWarning``.
        """
        hook = self.reset_hook
        if hook is not None and self.mode != "real":
            try:
                if callable(hook):
                    hook(self)
                else:
                    for step in hook:
                        self.call(step["tool"], dict(step.get("args") or {}), actor="system")
            except Exception as e:
                msg = f"Component {self.name!r}: the reset hook failed, so the sandbox may not be clean: {e!r}"
            else:
                if self._ctx is not None:
                    self._ctx.record(component=self.name, op="state_reset", args={"snapshot": snapshot_id},
                                     actor="system")
                return
        else:
            msg = (f"Component {self.name!r} runs in {self.mode} mode; agentfixture can't restore its state, "
                   "so changes made earlier in this run are still there.")
        warnings.warn(msg, RemoteStateWarning, stacklevel=3)
        if self._ctx is not None:
            self._ctx.record(component=self.name, op="state_not_restored", args={"snapshot": snapshot_id},
                             error=msg, actor="system")

    def dump(self) -> dict[str, Any]:
        return {}

    def view(self) -> ViewSpec:
        target = " ".join(self.command) if self.command is not None else self.url
        return ViewSpec(self.view_kind, {"mode": self.mode, "remote": target})

    def describe(self) -> list[str]:
        return [f"{self.mode} MCP server with {len(self._specs)} tools"]

    def __repr__(self) -> str:
        return f"<Remote {self.name!r} mode={self.mode} tools={list(self._specs)}>"


async def _list_all_tools(session: Any) -> list[Any]:
    """Every tool the server offers, following pagination cursors."""
    page = await session.list_tools()
    tools = list(_get(page, "tools") or [])
    cursor = _get(page, "next_cursor", "nextCursor")
    seen: set[str] = set()
    while cursor and cursor not in seen:
        seen.add(cursor)
        import mcp.types as types

        page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
        tools.extend(_get(page, "tools") or [])
        cursor = _get(page, "next_cursor", "nextCursor")
    return tools
