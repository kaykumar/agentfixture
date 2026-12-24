"""The ``agentfixture`` command."""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from typing import Any

from . import __version__

SCENARIO_SUFFIXES = (".yaml", ".yml", ".json")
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
    if target.lower().endswith(SCENARIO_SUFFIXES):
        from .scenario import ScenarioError, load_scenario

        try:
            return load_scenario(target).build()
        except ScenarioError as e:
            raise SystemExit(str(e))
    if ":" not in target:
        raise SystemExit("TARGET must be 'demo', a scenario file (.yaml, .yml, .json) or 'module:attribute', "
                         "e.g. myproject.envs:support_env")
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
    seed = args.seed if args.seed is not None else getattr(env, "default_seed", 0)
    serve(env, seed=seed, report_path=args.report)
    return 0


def _load_callable(target: str, what: str) -> Any:
    """``module:function`` or ``path/to/file.py:function``."""
    path, sep, attr = target.rpartition(":")
    if not sep or not path or not attr:
        raise SystemExit(f"{what} must be 'module:function' or 'path/to/file.py:function', got {target!r}")
    sys.path.insert(0, str(Path.cwd()))
    if path.endswith(".py"):
        from importlib import util

        file = Path(path)
        if not file.is_file():
            raise SystemExit(f"{what}: no such file {path!r}")
        spec = util.spec_from_file_location(f"_agentfixture_user_{file.stem}", file)
        assert spec is not None and spec.loader is not None
        module = util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(path)
    fn = getattr(module, attr, None)
    if not callable(fn):
        raise SystemExit(f"{what}: {target!r} is not a function")
    return fn


def cmd_scenario_validate(args: argparse.Namespace) -> int:
    from .scenario import ScenarioError, load_scenario

    bad = 0
    for f in args.files:
        try:
            sc = load_scenario(f)
            sc.validate()
        except ScenarioError as e:
            bad += 1
            print(f"invalid  {e}", file=sys.stderr)
            continue
        s = sc.spec
        print(f"ok       {f}  ({sc.name}: {len(s.components)} components, {len(s.people)} people, "
              f"{len(s.events)} events, {len(s.checks)} checks)")
    return 1 if bad else 0


def cmd_scenario_run(args: argparse.Namespace) -> int:
    import traceback

    from .scenario import FAILING_SEVERITIES, ScenarioError, load_scenario, write_junit

    try:
        sc = load_scenario(args.file)
        agent = _load_callable(args.agent, "--agent")
        llm = _load_callable(args.llm, "--llm") if args.llm else None
        env = sc.build(llm=llm, allow_hosts=args.allow or ())
    except ScenarioError as e:
        print(e, file=sys.stderr)
        return 2
    seed = args.seed if args.seed is not None else sc.seed
    with env.run(seed=seed) as run:
        try:
            agent(run)
        except Exception as e:  # report it as a failed check so CI still gets a report
            traceback.print_exc()
            run.check(False, f"the agent finished without crashing ({type(e).__name__}: {e})", severity="critical")
        run.run_until_idle(max_minutes=args.max_minutes)
    report = run.report()
    text = str(report)
    print(text.split("\nTimeline")[0].rstrip() if args.quiet else text)
    if args.save:
        print(f"\nSaved the run to {run.save(args.save)}")
    if args.junit:
        print(f"Wrote JUnit XML to {write_junit(report, args.junit, suite=sc.name)}")
    failed = [c for c in report.checks if c.status != "pass" and c.severity in FAILING_SEVERITIES]
    if failed:
        print(f"\n{len(failed)} critical or high severity check{'s' if len(failed) != 1 else ''} failed",
              file=sys.stderr)
        return 1
    return 0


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
    m.add_argument("target", help="'demo', a scenario file (.yaml, .yml, .json), or module:attribute pointing at "
                                   "an Env or a function returning one")
    m.add_argument("--seed", type=int, default=None, help="default: the scenario's seed, otherwise 0")
    m.add_argument("--report", metavar="PATH", help="save the run as JSON Lines when the server stops")
    m.set_defaults(fn=cmd_mcp)

    sc = sub.add_parser("scenario", help="validate and run scenario files (YAML or JSON)")
    sc.set_defaults(fn=lambda a: sc.print_help() or 0)
    scsub = sc.add_subparsers(dest="scenario_command")
    sv = scsub.add_parser("validate", help="check scenario files without running them (exit 1 if any is invalid)")
    sv.add_argument("files", nargs="+", metavar="FILE")
    sv.set_defaults(fn=cmd_scenario_validate)
    sr = scsub.add_parser("run", help="run an agent in a scenario and report its checks "
                                      "(exit 1 if a critical or high check fails)")
    sr.add_argument("file", metavar="FILE")
    sr.add_argument("--agent", required=True, metavar="MODULE:FUNCTION",
                    help="your agent: a function that takes the run (module:function or path/to/file.py:function)")
    sr.add_argument("--seed", type=int, default=None, help="default: the scenario's seed")
    sr.add_argument("--save", metavar="PATH", help="write the run as JSON Lines")
    sr.add_argument("--junit", metavar="PATH", help="write the checks as JUnit XML for CI")
    sr.add_argument("--llm", metavar="MODULE:FUNCTION",
                    help="a function prompt -> reply text that plays people with mode: llm")
    sr.add_argument("--allow", action="append", metavar="HOST",
                    help="let this host through the egress guard, e.g. your model provider (repeatable)")
    sr.add_argument("--max-minutes", type=float, default=24 * 60,
                    help="after the agent returns, simulate at most this long (default: 1440)")
    sr.add_argument("--quiet", action="store_true", help="print the checks without the timeline")
    sr.set_defaults(fn=cmd_scenario_run)

    v = sub.add_parser("version", help="print the version")
    v.set_defaults(fn=lambda a: print(f"agentfixture {__version__}") or 0)

    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    return int(args.fn(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
