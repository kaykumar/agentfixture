"""The ``agentfixture`` command."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"


def _style(text: str, code: str) -> str:
    return f"{code}{text}{RESET}" if sys.stdout.isatty() else text


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import POLICY, run_demo

    if not args.quiet:
        print(_style("agentfixture demo: a support agent handles a refund at a virtual company", BOLD))
        print(_style("Everything here is virtual: Teams, email, payments, the bank and the database.", DIM))
        print()
        print(_style("Agent policy:", BOLD))
        print("\n".join(f"  {line}" for line in POLICY.splitlines()[1:]))
        print()
        print(_style("What happened:", BOLD))
    run = run_demo(seed=args.seed, verbose=not args.quiet)
    report = run.report()
    print()
    if not args.quiet:
        print(_style("The world afterwards:", BOLD))
        for name, comp in run.components.items():
            print(f"  [{name}]")
            for line in comp.describe():
                print(f"    {line[:110]}")
        print()
    print(report)
    if args.save:
        path = run.save(args.save)
        print(f"\nSaved the run to {path}")
    if not args.quiet:
        print()
        print(_style("One check failed on purpose: the agent waited for finance before writing to Dana,", DIM))
        print(_style("so she didn't hear back within 15 minutes. That's the kind of thing agentfixture is for.", DIM))
    return 0


def cmd_components(args: argparse.Namespace) -> int:
    from .registry import discover

    infos = discover()
    if not infos:
        print("No components installed.")
        return 0
    width = max(len(i.name) for i in infos)
    for i in infos:
        line = f"  {i.name:<{width}}  {i.summary or ''}"
        if i.package != "agentfixture":
            line += f"  ({i.package})"
        if i.error:
            line += f"  [failed to load: {i.error}]"
        print(line)
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    from .scaffold import new_component

    try:
        path = new_component(args.name, Path(args.dir))
    except (ValueError, FileExistsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Created {path}")
    print("Next:")
    print(f"  cd {path}")
    print("  pip install -e '.[dev]'")
    print("  pytest")
    return 0


def _load_env(target: str) -> Any:
    from .env import Env

    if target == "demo":
        from .demo import build_env

        return build_env()
    if ":" not in target:
        raise SystemExit("TARGET must be 'demo' or 'module:attribute', e.g. myproject.envs:support_env")
    module_name, attr = target.split(":", 1)
    sys.path.insert(0, str(Path.cwd()))
    obj = getattr(importlib.import_module(module_name), attr)
    if callable(obj) and not isinstance(obj, Env):
        obj = obj()
    if not isinstance(obj, Env):
        raise SystemExit(f"{target} is not an agentfixture Env (got {type(obj).__name__})")
    return obj


def cmd_mcp(args: argparse.Namespace) -> int:
    try:
        from .mcp_server import serve
    except ImportError:
        print("The MCP server needs the 'mcp' extra: pip install 'agentfixture[mcp]'", file=sys.stderr)
        return 2
    env = _load_env(args.target)
    serve(env, seed=args.seed, report_path=args.report)
    return 0


def _load_component(target: str) -> Any:
    """``module:attr`` (a component, or a class or function returning one) or an installed component's name."""
    from .sdk.component import Component

    if ":" in target:
        module_name, attr = target.split(":", 1)
        sys.path.insert(0, str(Path.cwd()))
        obj = getattr(importlib.import_module(module_name), attr)
    else:
        from .registry import get

        try:
            obj = get(target)
        except LookupError as e:
            raise SystemExit(f"{e} TARGET can also be module:attribute, e.g. myproject.flavours:crm")
    if callable(obj) and not isinstance(obj, Component):
        obj = obj()
    if not isinstance(obj, Component):
        raise SystemExit(f"{target} is not an agentfixture component (got {type(obj).__name__})")
    return obj


def cmd_capture(args: argparse.Namespace) -> int:
    from .parity import CaptureError, MCPNotInstalled, capture_tools

    try:
        data = capture_tools(args.command, url=args.url)
    except MCPNotInstalled as e:
        print(e, file=sys.stderr)
        return 2
    except CaptureError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if args.output in (None, "-"):
        sys.stdout.write(text)
    else:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Saved {len(data['tools'])} tools to {args.output}", file=sys.stderr)
    return 0


def cmd_parity(args: argparse.Namespace) -> int:
    from .parity import CaptureError, MCPNotInstalled, capture_tools, compare

    component = _load_component(args.target)
    if args.against:
        reference: Any = args.against
        label = args.against
    else:
        try:
            reference = capture_tools(args.against_command, url=args.against_url)
        except MCPNotInstalled as e:
            print(e, file=sys.stderr)
            return 2
        except CaptureError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        label = "the live server"
    try:
        report = compare(component, reference, prefix=f"{component.name}_" if args.exposed else "",
                         reference_name=label)
    except (OSError, ValueError) as e:
        print(f"error: can't read the reference: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report.to_dict(), indent=2) if args.json else report)
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentfixture", description="Virtual worlds for AI agents.")
    p.add_argument("--version", action="version", version=f"agentfixture {__version__}")
    sub = p.add_subparsers(dest="command")

    d = sub.add_parser("demo", help="run a support-agent scenario in a virtual company (offline, free)")
    d.add_argument("--seed", type=int, default=7)
    d.add_argument("--save", metavar="PATH", help="write the run as JSON Lines")
    d.add_argument("--quiet", action="store_true", help="print only the report")
    d.set_defaults(fn=cmd_demo)

    c = sub.add_parser("components", help="list installed components, including community ones")
    c.set_defaults(fn=cmd_components)

    n = sub.add_parser("new", help="scaffold a new component package")
    n.add_argument("kind", choices=["component"])
    n.add_argument("name", help="component name, e.g. robinhood")
    n.add_argument("--dir", default=".", help="where to create the package (default: current directory)")
    n.set_defaults(fn=cmd_new)

    m = sub.add_parser("mcp", help="serve an environment's tools over MCP (stdio)")
    m.add_argument("target", help="'demo' or module:attribute pointing at an Env or a function returning one")
    m.add_argument("--seed", type=int, default=0)
    m.add_argument("--report", metavar="PATH", help="save the run as JSON Lines when the server stops")
    m.set_defaults(fn=cmd_mcp)

    cap = sub.add_parser("capture", help="save an MCP server's tools/list as JSON (for flavours and parity)")
    src = cap.add_mutually_exclusive_group(required=True)
    src.add_argument("--command", help="command that starts the MCP server over stdio, in quotes")
    src.add_argument("--url", help="URL of an MCP server over streamable HTTP")
    cap.add_argument("-o", "--output", help="file to write (default: print to stdout)")
    cap.set_defaults(fn=cmd_capture)

    par = sub.add_parser("parity", help="compare a component's tools with a captured or live MCP server")
    par.add_argument("target", help="module:attribute pointing at a component (or a class or function returning one), or an installed component's name")
    ref = par.add_mutually_exclusive_group(required=True)
    ref.add_argument("--against", metavar="TOOLS_JSON", help="a saved tools/list (from `agentfixture capture`)")
    ref.add_argument("--against-command", metavar="CMD", help="start this MCP server over stdio and compare live")
    ref.add_argument("--against-url", metavar="URL", help="compare live with an MCP server over streamable HTTP")
    par.add_argument("--exposed", action="store_true",
                     help="compare names as the run exposes them (<component>_<tool>)")
    par.add_argument("--json", action="store_true", help="print the result as JSON")
    par.set_defaults(fn=cmd_parity)

    v = sub.add_parser("version", help="print the version")
    v.set_defaults(fn=lambda a: print(f"agentfixture {__version__}") or 0)

    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    return int(args.fn(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
