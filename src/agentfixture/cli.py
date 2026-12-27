"""The ``agentfixture`` command."""

from __future__ import annotations

import argparse
import importlib
import json
import os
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
    studio = None
    if args.studio:
        from .studio.demo import run_demo_live

        run, studio = run_demo_live(seed=args.seed, port=args.port, open_browser=not args.no_open, pace=args.pace,
                                    say=None if args.quiet else print)
    else:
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
    if studio is not None:
        print(f"\nEnv Studio is showing the run at {studio.url}")
        print("Join in: pick a person in the box under the teams or email view and write to the agent.")
        _serve(studio, args.serve_for)
    return 0


def _serve(studio: Any, seconds: float | None) -> None:
    """Keep serving until Ctrl-C (or for ``seconds``), then stop the server."""
    if seconds is None:
        print("Press Ctrl-C to stop.")
    try:
        studio.wait(seconds)
    except KeyboardInterrupt:
        print()
    finally:
        studio.close()


def cmd_studio(args: argparse.Namespace) -> int:
    import webbrowser

    from .studio import Studio, write_html

    path = Path(args.path)
    if not path.is_file():
        print(f"error: no such file: {path}", file=sys.stderr)
        return 2
    try:
        if args.out:
            out = write_html(path, args.out)
            print(f"Wrote {out}. Open it in any browser; it works offline.")
            return 0
        studio = Studio.replay(path, port=args.port)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Env Studio is replaying {path.name} at {studio.url}")
    if not args.no_open:
        webbrowser.open(studio.url)
    _serve(studio, args.serve_for)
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
    from .scaffold import new_adapter, new_component, new_flavour

    try:
        adapter_opts = [o for o, v in (("--image", args.image), ("--port", args.port), ("--binary", args.binary),
                                       ("--ready-path", args.ready_path)) if v is not None]
        if args.kind != "adapter" and adapter_opts:
            raise ValueError(f"{', '.join(adapter_opts)} {'is' if len(adapter_opts) == 1 else 'are'} for "
                             "`agentfixture new adapter`")
        if args.kind != "flavour" and (args.engine != "chat" or args.from_mcp):
            raise ValueError("--engine and --from-mcp are for `agentfixture new flavour`")
        if args.kind == "flavour":
            path = new_flavour(args.name, Path(args.dir), engine=args.engine, from_mcp=args.from_mcp)
        elif args.kind == "adapter":
            if args.image is None or args.port is None:
                raise ValueError("`agentfixture new adapter` needs --image (the emulator's Docker image) and --port "
                                 "(the port it listens on inside the container)")
            path = new_adapter(args.name, Path(args.dir), image=args.image, port=args.port,
                               ready_path=args.ready_path or "/", binary=args.binary)
        else:
            path = new_component(args.name, Path(args.dir))
    except (ValueError, FileExistsError, OSError) as e:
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
    if args.config and args.target:
        raise SystemExit("Give either TARGET or --config, not both")
    if args.config:
        from .env import Env

        env = Env.from_config(args.config, profile=args.profile)
    elif args.target:
        env = _load_env(args.target)
    else:
        raise SystemExit("Give a TARGET ('demo' or module:attribute) or --config agentfixture.yaml")
    if args.only:
        from .profiles import only

        env = only(env, [n.strip() for n in args.only.split(",") if n.strip()])
    seed = args.seed if args.seed is not None else getattr(env, "default_seed", 0)
    serve(env, seed=seed, report_path=args.report)
    return 0


def _env_option(item: str) -> tuple[str, str]:
    """``KEY=VALUE``, or ``KEY`` to pass this shell's value (like ``docker run -e``)."""
    key, sep, value = item.partition("=")
    if not key:
        raise SystemExit(f"-e takes KEY=VALUE or KEY, got {item!r}")
    if not sep:
        if key not in os.environ:
            raise SystemExit(f"-e {key}: no such variable in this shell")
        value = os.environ[key]
    return key, value


def cmd_isolate(args: argparse.Namespace) -> int:
    from .guard import ProductionCredentialsError
    from .isolation import IsolationError

    cmd = list(args.cmd)
    if not cmd:
        raise SystemExit("Give the agent's command after --, e.g. agentfixture isolate --config agentfixture.yaml "
                         "--image python:3.12-slim -- python agent.py")
    if args.config and args.target:
        raise SystemExit("Give either TARGET or --config, not both")
    if args.config:
        from .env import Env

        env = Env.from_config(args.config, profile=args.profile)
    elif args.target:
        env = _load_env(args.target)
    else:
        raise SystemExit("Give a TARGET ('demo', a scenario file or module:attribute) or --config agentfixture.yaml")
    if args.only:
        from .profiles import only

        env = only(env, [n.strip() for n in args.only.split(",") if n.strip()])
    seed = args.seed if args.seed is not None else getattr(env, "default_seed", 0)
    options: dict[str, Any] = {"env": dict(_env_option(e) for e in args.env), "volumes": args.volume,
                               "workdir": args.workdir, "docker_args": args.docker_arg,
                               "mcp": False if args.no_mcp else None}
    if args.allow is not None:
        options["allow"] = args.allow
    if args.sidecar_image:
        options["sidecar_image"] = args.sidecar_image
    try:
        with env.run(seed=seed) as run:
            result = run.isolated(cmd, image=args.image, timeout=args.timeout, **options)
            run.run_until_idle(max_minutes=args.max_minutes)
    except (IsolationError, ProductionCredentialsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    report = run.report()
    print()
    text = str(report)
    print(text.split("\nTimeline")[0].rstrip() if args.quiet else text)
    if args.report:
        print(f"\nSaved the run to {run.save(args.report)}")
    if result.timed_out:
        print(f"\nThe agent timed out after {args.timeout:g}s", file=sys.stderr)
    if result.returncode != 0:
        return result.returncode
    if report.blocked:
        print(f"\nThe agent tried to reach {len(report.blocked)} blocked host"
              f"{'s' if len(report.blocked) != 1 else ''}", file=sys.stderr)
        return 1
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    from .connect import ConnectError, connect

    try:
        return connect(args.client, project=Path(args.dir), config=args.config, profile=args.profile,
                       name=args.name, report=None if args.no_report else args.report, use_path=args.use_path,
                       print_only=args.print, uninstall=args.remove)
    except ConnectError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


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



def _openenv_options(args: argparse.Namespace) -> dict[str, Any]:
    opts: dict[str, Any] = {"max_steps": args.max_steps or None, "settle_minutes": args.settle_minutes,
                            "critical_failure_reward": args.critical_reward, "max_concurrent_envs": args.max_sessions}
    for key in ("max_minutes", "shaping", "task", "seed", "profile"):
        value = getattr(args, key)
        if value is not None:
            opts[key] = value
    return opts


def _openenv_module(name: str) -> Any:
    try:
        return importlib.import_module(f"agentfixture.integrations.{name}")
    except ImportError as e:
        print(f"{e}\nThe OpenEnv integration needs the 'openenv' extra (Python 3.11+): "
              "pip install 'agentfixture[openenv]'", file=sys.stderr)
        return None


def cmd_openenv_serve(args: argparse.Namespace) -> int:
    mod = _openenv_module("openenv")
    if mod is None:
        return 2
    from .profiles import ConfigError
    from .scenario import ScenarioError

    try:
        mod.serve(args.target, args.host, args.port, serve_for=args.serve_for, **_openenv_options(args))
    except (ScenarioError, ConfigError, FileNotFoundError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print()
    return 0


def cmd_openenv_export(args: argparse.Namespace) -> int:
    mod = _openenv_module("openenv_export")
    if mod is None:
        return 2
    from .profiles import ConfigError
    from .scenario import ScenarioError

    opts = _openenv_options(args)
    try:
        out = mod.export(args.target, args.output, name=args.name, requirement=args.requirement, force=args.force,
                         port=args.port, **opts)
    except (ScenarioError, ConfigError, ValueError, FileNotFoundError, FileExistsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Wrote an OpenEnv environment package to {out}")
    print("Next:")
    print(f"  cd {out}")
    print("  openenv validate . --level static --skip-build")
    print("  openenv push            # publishes to the Hugging Face Hub")
    return 0


def cmd_profiles(args: argparse.Namespace) -> int:
    from .profiles import PROFILE_ENV_VAR, describe_profiles, selected_profile

    try:
        profiles = describe_profiles(args.config)
    except (OSError, ValueError, ImportError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    current = selected_profile()
    print(f"{args.config}  (selected: {current}, from ${PROFILE_ENV_VAR} or the default)")
    for name, info in profiles.items():
        print()
        print(_style(f"{'*' if name == current else ' '} {name}", BOLD))
        width = max((len(c) for c in info["modes"]), default=0)
        for comp, mode in info["modes"].items():
            print(f"    {comp:<{width}}  {mode}")
        egress = info["egress"]
        if egress not in (None, False):
            hosts = "nothing" if egress is True else ", ".join([egress] if isinstance(egress, str) else egress)
            print(f"    egress: deny all except {hosts}")
        cred = info["credentials"]
        print(f"    credentials: {cred if isinstance(cred, str) else cred.get('mode', 'warn')}")
        for rule in info["policy"]:
            print(f"    policy: {rule}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentfixture", description="Virtual worlds for AI agents.")
    p.add_argument("--version", action="version", version=f"agentfixture {__version__}")
    sub = p.add_subparsers(dest="command")

    d = sub.add_parser("demo", help="run a support-agent scenario in a virtual company (offline, free)")
    d.add_argument("--seed", type=int, default=7)
    d.add_argument("--save", metavar="PATH", help="write the run as JSON Lines")
    d.add_argument("--quiet", action="store_true", help="print only the report")
    d.add_argument("--studio", action="store_true", help="watch the run live in Env Studio, in your browser")
    d.add_argument("--port", type=int, default=0, help="Studio port (default: any free port)")
    d.add_argument("--no-open", action="store_true", help="don't open a browser; just print Studio's address")
    d.add_argument("--pace", type=float, metavar="SECONDS",
                   help="real seconds between actions while a Studio page is open (default 0.35)")
    d.add_argument("--serve-for", type=float, metavar="SECONDS",
                   help="stop serving Studio after this many seconds (default: until Ctrl-C)")
    d.set_defaults(fn=cmd_demo)

    st = sub.add_parser("studio", help="replay a saved run in Env Studio, in your browser")
    st.add_argument("path", help="a run saved as JSON Lines (run.save(path) or demo --save PATH)")
    st.add_argument("--port", type=int, default=0, help="port to serve on (default: any free port)")
    st.add_argument("--no-open", action="store_true", help="don't open a browser; just print the address")
    st.add_argument("--out", metavar="FILE.html", help="write one self-contained HTML file instead of serving")
    st.add_argument("--serve-for", type=float, metavar="SECONDS",
                    help="stop serving after this many seconds (default: until Ctrl-C)")
    st.set_defaults(fn=cmd_studio)

    c = sub.add_parser("components", help="list installed components, including community ones")
    c.set_defaults(fn=cmd_components)

    n = sub.add_parser("new", help="scaffold a new component, flavour or adapter package")
    n.add_argument("kind", choices=["component", "flavour", "adapter"])
    n.add_argument("name", help="component, flavour or adapter name, e.g. robinhood, hubspot or wiremock")
    n.add_argument("--dir", default=".", help="where to create the package (default: current directory)")
    n.add_argument("--engine", default="chat", metavar="ENGINE",
                   help="flavours: the engine underneath: chat, teams, slack, email, payments, bank, sql, crm, "
                        "or module:Class (default: chat)")
    n.add_argument("--from-mcp", metavar="SCHEMA.json",
                   help="flavours: a captured tools/list (agentfixture capture) to copy the tools from")
    n.add_argument("--image", metavar="IMAGE", help="adapters: the emulator's Docker image, e.g. wiremock/wiremock:3.9.1")
    n.add_argument("--port", type=int, metavar="N", help="adapters: the HTTP port the emulator listens on in the container")
    n.add_argument("--ready-path", metavar="PATH",
                   help="adapters: a path that answers once the emulator is ready, e.g. /health (default: /)")
    n.add_argument("--binary", metavar="CMD", help="adapters: the command that runs the emulator locally, without Docker")
    n.set_defaults(fn=cmd_new)

    m = sub.add_parser("mcp", help="serve an environment's tools over MCP (stdio)")
    m.add_argument("target", nargs="?", help="'demo', a scenario file (.yaml, .yml, .json), or module:attribute "
                                             "pointing at an Env or a function returning one")
    m.add_argument("--config", metavar="PATH", help="build the environment from agentfixture.yaml (or .json)")
    m.add_argument("--profile", help="profile in the config (default: $AGENTFIXTURE_PROFILE, else 'test')")
    m.add_argument("--only", metavar="NAMES", help="serve only these components (comma-separated)")
    m.add_argument("--seed", type=int, default=None, help="default: the scenario's seed, otherwise 0")
    m.add_argument("--report", metavar="PATH", help="save the run as JSON Lines when the server stops")
    m.set_defaults(fn=cmd_mcp)

    from .connect import CLIENTS, DEFAULT_REPORT

    con = sub.add_parser("connect", help="add agentfixture to an MCP client's config (Claude Code, Cursor, VS Code...)",
                         description="Write or update the client's MCP config so it finds agentfixture's tools "
                                     "with no code. Other servers in the file are kept.")
    con.add_argument("client", choices=list(CLIENTS))
    con.add_argument("--config", default="agentfixture.yaml", help="config file (default: agentfixture.yaml)")
    con.add_argument("--profile", help="profile to serve (default: $AGENTFIXTURE_PROFILE when the server starts, "
                                       "else 'test')")
    con.add_argument("--name", default="agentfixture", help="server name in the client (default: agentfixture)")
    con.add_argument("--report", default=DEFAULT_REPORT, metavar="PATH",
                     help=f"where the server saves the run when it stops (default: {DEFAULT_REPORT})")
    con.add_argument("--no-report", action="store_true", help="don't save the run")
    con.add_argument("--use-path", action="store_true",
                     help="start 'agentfixture' from PATH instead of this Python")
    con.add_argument("--dir", default=".", help="project folder (default: the current folder)")
    con.add_argument("--print", action="store_true", help="print the entry instead of writing it")
    con.add_argument("--remove", action="store_true", help="remove the entry")
    con.set_defaults(fn=cmd_connect)

    iso = sub.add_parser("isolate", help="run your agent's command in a Docker container whose only way out is the run",
                         usage="agentfixture isolate [TARGET | --config PATH] --image IMAGE [options] -- COMMAND...",
                         description="Start a run, serve its tools over MCP, and run COMMAND in a container on an "
                                     "internal Docker network: the run's services and the allowed hosts are its only "
                                     "way out. Blocked attempts are findings in the report. Exit code: the agent's, "
                                     "or 1 if it exited 0 but something was blocked. See docs/ISOLATION.md.")
    iso.add_argument("target", nargs="?", help="'demo', a scenario file (.yaml, .yml, .json), or module:attribute")
    iso.add_argument("--config", metavar="PATH", help="build the environment from agentfixture.yaml (or .json)")
    iso.add_argument("--profile", help="profile in the config (default: $AGENTFIXTURE_PROFILE, else 'test')")
    iso.add_argument("--only", metavar="NAMES", help="only these components (comma-separated)")
    iso.add_argument("--seed", type=int, default=None, help="default: the scenario's seed, otherwise 0")
    iso.add_argument("--image", required=True, help="the agent's Docker image, e.g. python:3.12-slim")
    iso.add_argument("--allow", action="append", metavar="HOST",
                     help="a host the agent may reach through the egress proxy, e.g. api.anthropic.com (repeatable; "
                          "default: the environment's deny_egress allow-list)")
    iso.add_argument("-e", "--env", action="append", default=[], metavar="KEY[=VALUE]",
                     help="an environment variable for the agent; KEY alone passes this shell's value (repeatable)")
    iso.add_argument("-v", "--volume", action="append", default=[], metavar="SRC:DST[:ro]",
                     help="mount into the agent's container, e.g. .:/app:ro (repeatable)")
    iso.add_argument("-w", "--workdir", help="working directory inside the container")
    iso.add_argument("--docker-arg", action="append", default=[], metavar="ARG",
                     help="another docker run option for the agent's container, e.g. --docker-arg=--user=1000")
    iso.add_argument("--no-mcp", action="store_true", help="don't serve the run's tools over MCP")
    iso.add_argument("--sidecar-image", metavar="IMAGE", help="image for the sidecars; needs python3 "
                                                              "(default: python:3.12-alpine)")
    iso.add_argument("--timeout", type=float, metavar="SECONDS", help="stop the agent after this long")
    iso.add_argument("--max-minutes", type=float, default=24 * 60,
                     help="after the agent exits, simulate at most this long (default: 1440)")
    iso.add_argument("--report", metavar="PATH", help="save the run as JSON Lines")
    iso.add_argument("--quiet", action="store_true", help="print the checks and findings without the timeline")
    iso.set_defaults(fn=cmd_isolate, cmd=[])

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

    pr = sub.add_parser("profiles", help="show each profile's component modes from a config file")
    pr.add_argument("config", nargs="?", default="agentfixture.yaml", help="config file (default: agentfixture.yaml)")
    pr.set_defaults(fn=cmd_profiles)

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

    episode = argparse.ArgumentParser(add_help=False)
    episode.add_argument("target", metavar="FILE", help="a scenario file or agentfixture.yaml (.yaml, .yml, .json)")
    episode.add_argument("--profile", help="config profile (default: $AGENTFIXTURE_PROFILE, else 'test')")
    episode.add_argument("--task", help="task text for the agent (default: the scenario's description)")
    episode.add_argument("--max-steps", type=int, default=50,
                         help="tool calls per episode, 0 for no limit (default 50)")
    episode.add_argument("--max-minutes", type=float, help="simulated minutes per episode (default: no limit)")
    episode.add_argument("--settle-minutes", type=float, default=24 * 60,
                         help="simulate this long after the episode ends, before scoring the checks (default 1440)")
    episode.add_argument("--critical-reward", type=float, default=0.0,
                         help="reward when a critical check fails (default 0.0)")
    episode.add_argument("--shaping", type=float, help="weight of per-step shaping rewards (default: off)")
    episode.add_argument("--seed", type=int, help="seed of the first episode when reset() gets none")
    episode.add_argument("--max-sessions", type=int, default=8, help="concurrent sessions (default 8)")

    oe = sub.add_parser("openenv", help="serve or export a world as an OpenEnv environment (RL training, evals)")
    oe.set_defaults(fn=lambda a: oe.print_help() or 0)
    oesub = oe.add_subparsers(dest="openenv_command")
    oes = oesub.add_parser("serve", parents=[episode], help="serve a world as an OpenEnv environment over HTTP")
    oes.add_argument("--host", default="127.0.0.1", help="interface to listen on (default 127.0.0.1)")
    oes.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    oes.add_argument("--serve-for", type=float, metavar="SECONDS", help="stop after this long (default: until Ctrl-C)")
    oes.set_defaults(fn=cmd_openenv_serve)
    oex = oesub.add_parser("export", parents=[episode],
                           help="write an OpenEnv environment package (openenv.yaml, server, Dockerfile) "
                                "for `openenv push`")
    oex.add_argument("-o", "--output", required=True, metavar="DIR", help="directory to write")
    oex.add_argument("--name", help="environment name (default: the world's name)")
    oex.add_argument("--requirement", metavar="SPEC",
                     help=f"pip requirement for agentfixture (default: agentfixture[openenv]=={__version__})")
    oex.add_argument("--port", type=int, default=8000, help="port the server listens on (default 8000)")
    oex.add_argument("--force", action="store_true", help="replace DIR if it isn't empty")
    oex.set_defaults(fn=cmd_openenv_export)

    v = sub.add_parser("version", help="print the version")
    v.set_defaults(fn=lambda a: print(f"agentfixture {__version__}") or 0)

    argv = sys.argv[1:] if argv is None else list(argv)
    command: list[str] | None = None
    first = next((a for a in argv if not a.startswith("-")), None)
    if first == "isolate" and "--" in argv:  # everything after -- is the agent's command, untouched
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = p.parse_args(argv)
    if command is not None:
        args.cmd = command
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    return int(args.fn(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
