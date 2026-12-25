"""Config files and profiles: one ``agentfixture.yaml``, one switch between simulated, sandbox and real.

    env = Env.from_config("agentfixture.yaml")                   # profile from $AGENTFIXTURE_PROFILE, else "test"
    env = Env.from_config("agentfixture.yaml", profile="staging")

Each component runs in one of three modes, picked per profile:

* ``sim``: the virtual component from the registry (``component: payments``).
* ``sandbox``: a ``Remote`` proxy to the vendor's MCP server, configured under ``sandbox:``.
* ``real``: the same, configured under ``real:``. Add a ``policy:`` for guarded real mode.

The file format is documented in ``docs/PROFILES.md``. Plain dicts and ``.json`` files work without
PyYAML; ``.yaml`` files need ``pip install 'agentfixture[yaml]'``.
"""

from __future__ import annotations

import copy
import importlib
import json
import os
import shlex
import sys
import warnings
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from .policy import Policy
from .remote import Remote
from .sdk.component import Component

PROFILE_ENV_VAR = "AGENTFIXTURE_PROFILE"
DEFAULT_PROFILE = "test"
MODES = ("sim", "sandbox", "real")

TOP_KEYS = {"name", "components", "profiles", "egress", "credentials", "policy", "tick"}
SETTING_KEYS = {"egress", "credentials", "policy", "tick"}
PROFILE_KEYS = {"default"} | SETTING_KEYS
COMPONENT_KEYS = {"component", "options", "record", "sandbox", "real", "remote"}
REMOTE_KEYS = {"command", "url", "env", "headers", "cwd", "tools", "hide", "timeout", "strip_prefix", "rename", "reset"}


class ConfigError(ValueError):
    """``agentfixture.yaml`` is malformed; the message says where."""


# -- loading --------------------------------------------------------------------
def load_config(source: str | os.PathLike[str] | Mapping[str, Any]) -> tuple[dict[str, Any], Path | None]:
    """Read a config from a ``.yaml``/``.yml``/``.json`` file or take a dict. Returns (data, path or None)."""
    if isinstance(source, Mapping):
        data, path = copy.deepcopy(dict(source)), None
    else:
        path = Path(source).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"No config file at {path}")
        text = path.read_text()
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = _load_yaml(text, path)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path or 'config'}: the top level must be a mapping")
    _validate(data)
    return data, path


def _load_yaml(text: str, path: Path) -> Any:
    try:
        import yaml
    except ImportError:
        raise ImportError(
            f"Reading {path.name} needs PyYAML: pip install 'agentfixture[yaml]'. "
            "Or write the same config as JSON, or pass a dict to Env.from_config()."
        ) from None
    return yaml.safe_load(text)


def _validate(data: dict[str, Any]) -> None:
    unknown = set(data) - TOP_KEYS
    if "humans" in unknown:
        raise ConfigError("humans: aren't supported in agentfixture.yaml yet; add people with "
                          "profiles.builder_from_config(...).with_humans(...)")
    if unknown:
        raise ConfigError(f"unknown top-level key(s) {sorted(unknown)}; expected {sorted(TOP_KEYS)}")
    comps = {} if data.get("components") is None else data["components"]
    if not isinstance(comps, dict):
        raise ConfigError("components: must be a mapping of component name to its settings")
    for name, spec in comps.items():
        where = f"components.{name}"
        if name in PROFILE_KEYS:
            raise ConfigError(f"{where}: {name!r} is reserved in profiles; pick another component name")
        if spec is None or isinstance(spec, str):
            continue
        if not isinstance(spec, dict):
            raise ConfigError(f"{where}: must be a component name or a mapping")
        bad = set(spec) - COMPONENT_KEYS
        if bad:
            raise ConfigError(f"{where}: unknown key(s) {sorted(bad)}; expected {sorted(COMPONENT_KEYS)}")
        if "options" in spec and not isinstance(spec["options"] or {}, dict):
            raise ConfigError(f"{where}.options: must be a mapping of constructor arguments")
        if "record" in spec and not isinstance(spec["record"], bool):
            raise ConfigError(f"{where}.record: must be true or false (whether the recording proxy logs agent "
                              "code's direct calls)")
        for mode in ("sandbox", "real", "remote"):
            if mode in spec:
                _validate_remote(spec[mode], f"{where}.{mode}")
    profiles = {} if data.get("profiles") is None else data["profiles"]
    if not isinstance(profiles, dict):
        raise ConfigError("profiles: must be a mapping of profile name to its settings")
    for pname, prof in profiles.items():
        prof = prof or {}
        if not isinstance(prof, dict):
            raise ConfigError(f"profiles.{pname}: must be a mapping")
        for key, val in prof.items():
            if key in SETTING_KEYS:
                continue
            if key != "default" and key not in comps:
                raise ConfigError(f"profiles.{pname}.{key}: no component named {key!r} (components: {', '.join(comps)})")
            if val not in MODES:
                raise ConfigError(f"profiles.{pname}.{key}: mode must be one of {', '.join(MODES)}, not {val!r}")


def _validate_remote(spec: Any, where: str) -> None:
    if not isinstance(spec, dict):
        raise ConfigError(f"{where}: must be a mapping with command: or url:")
    bad = set(spec) - REMOTE_KEYS
    if bad:
        raise ConfigError(f"{where}: unknown key(s) {sorted(bad)}; expected {sorted(REMOTE_KEYS)}")
    if ("command" in spec) == ("url" in spec):
        raise ConfigError(f"{where}: needs exactly one of command: or url:")
    if "rename" in spec and not isinstance(spec["rename"], dict):
        raise ConfigError(f"{where}.rename: must be a mapping of server tool name to exposed name")
    if "strip_prefix" in spec and not isinstance(spec["strip_prefix"], str):
        raise ConfigError(f"{where}.strip_prefix: must be a string, like slack_")
    if "reset" in spec:
        if where.endswith(".real"):
            raise ConfigError(f"{where}.reset: reset hooks aren't allowed in real mode, so cleanup can never run "
                              "against production. Put it in the sandbox: section.")
        reset = spec["reset"]
        ok = (isinstance(reset, str) and ":" in reset) or (
            isinstance(reset, list) and all(isinstance(x, dict) and isinstance(x.get("tool"), str) for x in reset))
        if not ok:
            raise ConfigError(f"{where}.reset: must be 'module:function' or a list of {{tool: <name>, args: {{...}}}}")


# -- resolving profiles ----------------------------------------------------------
def profile_names(data: Mapping[str, Any]) -> list[str]:
    return list(data.get("profiles") or {DEFAULT_PROFILE: {}})


def selected_profile(profile: str | None = None) -> str:
    """The profile to use: the argument, else ``$AGENTFIXTURE_PROFILE``, else ``"test"``."""
    return profile or os.environ.get(PROFILE_ENV_VAR) or DEFAULT_PROFILE


def _profile(data: Mapping[str, Any], profile: str) -> dict[str, Any]:
    profiles = data.get("profiles") or {DEFAULT_PROFILE: {"default": "sim"}}
    if profile not in profiles:
        raise ConfigError(f"No profile named {profile!r}; profiles: {', '.join(profiles)}")
    return dict(profiles[profile] or {})


def resolve_modes(data: Mapping[str, Any], profile: str) -> dict[str, str]:
    """Component name -> mode for one profile (per-component setting, else the profile's default, else sim)."""
    prof = _profile(data, profile)
    default = prof.get("default", "sim")
    out = {}
    for name in data.get("components") or {}:
        out[name] = prof.get(name, default)
    return out


def describe_profiles(source: str | os.PathLike[str] | Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Every profile with its modes and settings, for ``agentfixture profiles``. Doesn't connect to anything."""
    data, _ = load_config(source)
    out: dict[str, dict[str, Any]] = {}
    for p in profile_names(data):
        settings = _settings(data, p)
        policy = Policy.from_config(settings.get("policy"))
        out[p] = {"modes": resolve_modes(data, p), "egress": settings.get("egress"),
                  "credentials": settings.get("credentials", "warn"), "policy": policy.describe()}
    return out


def _settings(data: Mapping[str, Any], profile: str) -> dict[str, Any]:
    """Top-level egress/credentials/policy/tick, overridden by the profile's own."""
    out = {k: data[k] for k in SETTING_KEYS if k in data}
    out.update({k: v for k, v in _profile(data, profile).items() if k in SETTING_KEYS})
    return out


# -- building ---------------------------------------------------------------------
def _component_class(ref: str, where: str) -> Any:
    if ":" in ref:
        module, attr = ref.split(":", 1)
        try:
            return getattr(importlib.import_module(module), attr)
        except (ImportError, AttributeError) as e:
            raise ConfigError(f"{where}: can't import {ref!r}: {e}") from None
    from .registry import get

    try:
        return get(ref)
    except LookupError as e:
        raise ConfigError(f"{where}: {e}") from None


def _virtual(name: str, spec: dict[str, Any]) -> Component:
    where = f"components.{name}"
    factory = _component_class(spec.get("component") or name, where)
    options = dict(spec.get("options") or {})
    if "record" in spec:
        options["record"] = spec["record"]
    try:
        comp = factory(name=name, **options)
    except TypeError as e:
        if "record" in spec and "record" in str(e):
            raise ConfigError(f"{where}.record: {spec.get('component') or name!r} has no recording proxy "
                              "(only adapters that start emulators do)") from None
        raise ConfigError(f"{where}.options: {e}") from None
    if not isinstance(comp, Component):
        raise ConfigError(f"{where}: {spec.get('component') or name!r} didn't make a Component (got {type(comp).__name__})")
    return comp


def _remote(name: str, spec: dict[str, Any], mode: str, base: Path | None) -> Remote:
    rspec = spec.get(mode) or spec.get("remote")
    if rspec is None:
        raise ConfigError(
            f"components.{name}: profile runs it in {mode} mode but there's no {mode}: (or remote:) section saying "
            f"how to reach its MCP server. Add one, or set `{name}: sim` in the profile."
        )
    command = rspec.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    cwd = rspec.get("cwd")
    if cwd and base is not None and not Path(cwd).is_absolute():
        cwd = str((base / cwd).resolve())
    defaults = _virtual(name, spec).tools() if spec.get("component") else None
    reset = rspec.get("reset") if mode != "real" else None  # a shared remote: section never resets production
    if isinstance(reset, str):
        reset = _component_class(reset, f"components.{name}.{mode if mode in spec else 'remote'}.reset")
    return Remote(
        name, command=command, url=rspec.get("url"), env=rspec.get("env"), headers=rspec.get("headers"), cwd=cwd,
        mode=mode, tools=rspec.get("tools"), hide=rspec.get("hide") or (), defaults=defaults,
        timeout=float(rspec.get("timeout", 60)), strip_prefix=rspec.get("strip_prefix"), rename=rspec.get("rename"),
        reset=reset,
    )


def builder_from_config(source: str | os.PathLike[str] | Mapping[str, Any], profile: str | None = None) -> Any:
    """Like ``Env.from_config`` but returns the ``EnvBuilder``, so you can add people or more components."""
    from .env import EnvBuilder

    data, path = load_config(source)
    profile = selected_profile(profile)
    modes = resolve_modes(data, profile)
    settings = _settings(data, profile)
    name = data.get("name") or (path.stem if path and path.stem != "agentfixture" else "env")
    b = EnvBuilder(str(name))
    allow_vars: list[str] = []
    remote_hosts: list[str] = []
    for cname, raw in (data.get("components") or {}).items():
        spec = {"component": raw} if isinstance(raw, str) else dict(raw or {})
        mode = modes[cname]
        if mode == "sim":
            if not spec.get("component") and "remote" in spec:
                raise ConfigError(f"components.{cname}: has only a remote: server, so it can't run in sim mode")
            b.with_(_virtual(cname, spec))
            continue
        r = _remote(cname, spec, mode, path.parent if path else None)
        allow_vars.extend(r.credential_vars)
        if r.url:
            host = urlparse(r.url).hostname
            if host and "${" not in host:
                remote_hosts.append(host)
        b.with_(r)

    egress = settings.get("egress")
    if egress is not None and egress is not False:
        allow = [] if egress is True else ([egress] if isinstance(egress, str) else list(egress))
        b.deny_egress(allow=[*allow, *remote_hosts])
    cred = settings.get("credentials", "warn")
    if isinstance(cred, str):
        cred = {"mode": cred}
    if not isinstance(cred, dict):
        raise ConfigError("credentials: must be 'error', 'warn', 'off' or {mode: ..., allow: [...]}")
    try:
        # Variables a sandbox/real component reads its own keys from are allowed past the tripwire;
        # everything else in the environment is still checked.
        b.credentials(cred.get("mode", "warn"), allow=[*(cred.get("allow") or []), *allow_vars])
    except ValueError as e:
        raise ConfigError(f"credentials: {e}") from None
    if "tick" in settings:
        b.tick(float(settings["tick"]))
    try:
        policy = Policy.from_config(settings.get("policy"))
    except ValueError as e:
        raise ConfigError(str(e)) from None
    if policy.rules:
        b.policy(policy)
    b._source = {"config": str(path) if path else None, "profile": profile}
    return b


def build_env(source: str | os.PathLike[str] | Mapping[str, Any], profile: str | None = None) -> Any:
    """Build an ``Env`` from a config file or dict for one profile. See ``Env.from_config``."""
    return builder_from_config(source, profile).build()


def only(env: Any, names: list[str]) -> Any:
    """A copy of ``env`` with just these components (used by ``agentfixture mcp --only``)."""
    have = {c.name for c in env.components}
    missing = [n for n in names if n not in have]
    if missing:
        raise ConfigError(f"No component(s) named {missing} in this environment (have: {', '.join(sorted(have))})")
    out = copy.copy(env)
    out.components = [c for c in env.components if c.name in names]
    return out


# -- telling agents how to connect --------------------------------------------------
def needs_proxy(run: Any) -> bool:
    """Whether connecting straight to the vendor servers would lose something: the policy, the action log
    for production calls, or the tool names (a remote that renames its tools)."""
    remotes = [c for c in run.components.values() if isinstance(c, Remote)]
    return bool(remotes) and (
        getattr(run.env, "policy", None) is not None
        or any(r.mode == "real" or r.strip_prefix or r.rename for r in remotes)
    )


def mcp_servers(run: Any, target: str | None = None, *, proxy: bool | None = None) -> list[dict[str, Any]]:
    """How an agent should connect to each part of the run over MCP. See ``Run.mcp_servers``."""
    comps = list(run.components.values())
    remotes = [c for c in comps if isinstance(c, Remote)]
    if proxy is None:
        proxy = needs_proxy(run)
    local = comps if proxy else [c for c in comps if not isinstance(c, Remote)]
    out: list[dict[str, Any]] = []
    if local:
        args = ["-m", "agentfixture.cli", "mcp"]
        src = getattr(run.env, "source", None) or {}
        if target:
            args.append(target)
        elif src.get("config"):
            args += ["--config", src["config"], "--profile", src["profile"]]
        else:
            raise ValueError(
                "This environment wasn't loaded from a config file, so agentfixture can't tell how to start it in "
                "another process. Pass target='module:attribute' (an Env or a function returning one)."
                + (" (Real or renamed remote components, or a policy, route everything through agentfixture; "
                   "proxy=False connects straight to the vendor servers instead, without the policy or the log.)"
                   if len(local) != len([c for c in comps if not isinstance(c, Remote)]) else "")
            )
        if len(local) != len(comps):
            args += ["--only", ",".join(c.name for c in local)]
        args += ["--seed", str(run.seed)]
        modes = sorted({getattr(c, "mode", "sim") for c in local})
        out.append({"name": "agentfixture", "mode": ",".join(modes), "components": [c.name for c in local],
                    "type": "stdio", "command": sys.executable, "args": args})
    if not proxy:
        if needs_proxy(run):
            warnings.warn("Direct connections to sandbox/real MCP servers bypass the policy and the action log, and "
                          "show the servers' own tool names; leave proxy unset (or True) to route them through "
                          "agentfixture.", stacklevel=3)
        for r in remotes:
            out.append({"name": r.name, "mode": r.mode, "components": [r.name], **r.connection()})
    return out


def mcp_config(servers: list[dict[str, Any]]) -> dict[str, Any]:
    """``run.mcp_servers()`` as the ``mcpServers`` mapping Claude Code and the Agent SDKs take."""
    keys = ("type", "command", "args", "env", "cwd", "url", "headers")
    return {s["name"]: {k: s[k] for k in keys if k in s} for s in servers}
