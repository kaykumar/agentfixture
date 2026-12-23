"""The ``agentfixture`` command."""

from __future__ import annotations

import argparse
import importlib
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
        print(_style("agentfixture demo: a support agent handles a refund at a fake company", BOLD))
        print(_style("Nothing here is real: Teams, email, payments, the bank and the database are all stand-ins.", DIM))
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentfixture", description="Fake worlds for AI agents.")
    p.add_argument("--version", action="version", version=f"agentfixture {__version__}")
    sub = p.add_subparsers(dest="command")

    d = sub.add_parser("demo", help="run a support-agent scenario in a fake company (offline, free)")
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

    v = sub.add_parser("version", help="print the version")
    v.set_defaults(fn=lambda a: print(f"agentfixture {__version__}") or 0)

    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    return int(args.fn(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
