"""Write an agentfixture world as a standard OpenEnv environment package, ready for ``openenv push``.

    agentfixture openenv export examples/scenarios/refund_over_limit.yaml -o envs/acme_refunds
    cd envs/acme_refunds && openenv validate . --level static --skip-build && openenv push

The package holds a copy of the scenario (or config) and a two-line ``server/app.py`` that serves it with
``agentfixture.integrations.openenv.create_app``, plus the files OpenEnv expects: ``openenv.yaml``,
``pyproject.toml``, ``server/Dockerfile``, ``server/requirements.txt``, ``validation/runtime.json``, a README with
Hugging Face Space front matter, and ``client.py`` with the typed client under the names ``AutoEnv`` looks for.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from .. import __version__
from .openenv import FINISH_TOOL, AgentFixtureEnvironment

__all__ = ["export", "package_name"]

TEXT_SUFFIXES = (".yaml", ".yml", ".json")


def package_name(name: str) -> str:
    """A Python identifier from a world's name: ``acme-refunds`` -> ``acme_refunds``."""
    out = re.sub(r"[^0-9a-zA-Z]+", "_", name).strip("_").lower() or "agentfixture_world"
    return f"world_{out}" if out[0].isdigit() else out


def _class_prefix(pkg: str) -> str:
    # The names OpenEnv's AutoEnv derives from the manifest name: "<Pascal>Env" and "<Pascal>Action".
    base = (pkg if pkg.endswith("_env") else f"{pkg}_env").replace("_env", "")
    return "".join(w.capitalize() for w in base.split("_") if w) or "World"


def _yaml_str(value: str) -> str:
    return json.dumps(value)  # JSON strings are valid YAML scalars


def export(source: str | Path, out: str | Path, *, name: str | None = None, profile: str | None = None,
           requirement: str | None = None, force: bool = False, port: int = 8000,
           max_concurrent_envs: int = 8, **options: Any) -> Path:
    """Write the package for the scenario or config at ``source`` into ``out`` and return ``out``.

    ``requirement`` is the pip requirement for agentfixture in the package (default
    ``agentfixture[openenv]==<this version>``; pass a URL or path to use an unreleased build). ``options``
    are ``AgentFixtureEnvironment``'s (``max_steps``, ``settle_minutes``...) and are written into ``server/app.py``.
    """
    src = Path(source)
    if not src.is_file() or src.suffix.lower() not in TEXT_SUFFIXES:
        raise ValueError(f"{src}: export needs a scenario or config file (.yaml, .yml or .json)")
    code = [k for k, v in options.items() if callable(v)]
    if code:
        raise ValueError(f"export writes its options into server/app.py, so they must be plain values, not {code}")
    env = AgentFixtureEnvironment(src, profile=profile, **options)  # validates the world and the options
    try:
        run = env.world.run(seed=env.base_seed)
        tools = [t.name for t in env._tools(run)]
    finally:
        env.close()
    world_name = env.world.name
    pkg = package_name(name or world_name)
    prefix = _class_prefix(pkg)
    dest = Path(out)
    if dest.exists() and any(dest.iterdir()):
        if not force:
            raise FileExistsError(f"{dest} exists and isn't empty; pass force=True (--force) to overwrite it")
        shutil.rmtree(dest)
    (dest / "server").mkdir(parents=True, exist_ok=True)
    (dest / "world").mkdir(exist_ok=True)
    (dest / "validation").mkdir(exist_ok=True)
    shutil.copyfile(src, dest / "world" / src.name)

    req = requirement or f"agentfixture[openenv]=={__version__}"
    low = min(float(options.get("critical_failure_reward", 0.0)), 0.0)
    settings = {"env_name": world_name, "max_concurrent_envs": max_concurrent_envs, **options}
    if profile is not None:
        settings["profile"] = profile
    args = "".join(f",\n    {k}={v!r}" for k, v in settings.items())
    task = env.task
    files: dict[str, str] = {
        "openenv.yaml": _manifest(pkg, port, low, tools),
        "pyproject.toml": _pyproject(pkg, req, world_name),
        "README.md": _readme(pkg, prefix, world_name, task, src.name, tools, req, port),
        "__init__.py": _init(prefix, world_name),
        "client.py": _client(prefix, world_name),
        ".dockerignore": ".venv\n.git\n__pycache__/\n*.pyc\n",
        "server/__init__.py": f'"""Server for the {world_name} environment."""\n',
        "server/app.py": _app(world_name, src.name, args, port),
        "server/requirements.txt": f"{req}\n",
        "server/Dockerfile": _dockerfile(port),
        "validation/runtime.json": json.dumps({
            "plan_schema_version": "1",
            "reset": {"episode_id": f"{pkg}-smoke", "seed": env.base_seed},
            "actions": [{"type": "call_tool", "tool_name": "world_time", "arguments": {}},
                        {"type": "call_tool", "tool_name": FINISH_TOOL, "arguments": {}}],
        }, indent=2) + "\n",
    }
    for rel, text in files.items():
        (dest / rel).write_text(text, encoding="utf-8")
    return dest


def _manifest(pkg: str, port: int, low: float, tools: list[str]) -> str:
    declared = "".join(f"\n        - {t}" for t in tools)
    return f"""spec_version: 1
name: {pkg}
version: 0.1.0
type: space
runtime: fastapi
app: server.app:app
port: {port}
validation:
  execution:
    kind: openenv_ws
    probe_path: validation/runtime.json
    dockerfile: server/Dockerfile
    context: .
  reward:
    range: [{low}, 1.0]
    oracle_tolerance: 0.0
    floor_margin: 0.1
  resources:
    cpu: 1.0
    memory_mb: 1024
    disk_mb: 512
    episode_timeout_s: 300.0
  capabilities:
    verifier:
      kind: reward_channel
    declared_tools:{declared}
  types:
    tags: [agentfixture, tool-calling]
"""


def _pyproject(pkg: str, req: str, world_name: str) -> str:
    return f"""[build-system]
requires = ["setuptools>=45", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "openenv-{pkg}"
version = "0.1.0"
description = {_yaml_str(f"The agentfixture world {world_name!r} as an OpenEnv environment")}
requires-python = ">=3.10"
dependencies = [{_yaml_str(req)}]

[project.scripts]
server = "{pkg}.server.app:main"

[tool.setuptools]
include-package-data = true
packages = ["{pkg}", "{pkg}.server"]
package-dir = {{ "{pkg}" = ".", "{pkg}.server" = "server" }}

[tool.setuptools.package-data]
{pkg} = ["openenv.yaml", "world/*"]
"""


def _app(world_name: str, world_file: str, args: str, port: int) -> str:
    return f'''"""OpenEnv server for the agentfixture world {world_name!r} in ../world/{world_file}.

Generated by `agentfixture openenv export`. Every WebSocket session gets its own run of the world.

    uvicorn server.app:app --host 0.0.0.0 --port {port}
"""

from pathlib import Path

from agentfixture.integrations.openenv import create_app

WORLD = Path(__file__).resolve().parent.parent / "world" / {world_file!r}

app = create_app(
    WORLD{args},
)


def main() -> None:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default={port})
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
'''


def _init(prefix: str, world_name: str) -> str:
    return f'''"""The agentfixture world {world_name!r} as an OpenEnv environment."""

from .client import {prefix}Action, {prefix}Env, {prefix}Observation

__all__ = ["{prefix}Action", "{prefix}Env", "{prefix}Observation"]
'''


def _client(prefix: str, world_name: str) -> str:
    return f'''"""Client for the agentfixture world {world_name!r}. Actions are OpenEnv tool calls."""

from agentfixture.integrations.openenv import AgentFixtureEnv, AgentFixtureObservation, finish
from openenv.core.env_server.mcp_types import CallToolAction


class {prefix}Env(AgentFixtureEnv):
    """Typed client: reset() gives the task and tools; step(CallToolAction(...)) calls one; finish() ends."""


{prefix}Action = CallToolAction
{prefix}Observation = AgentFixtureObservation

__all__ = ["{prefix}Action", "{prefix}Env", "{prefix}Observation", "finish"]
'''


def _dockerfile(port: int) -> str:
    return f"""# Built by `openenv build` / `openenv push`, or: docker build -f server/Dockerfile -t my-env .
ARG BASE_IMAGE=ghcr.io/openenv/openenv-base:latest
FROM ${{BASE_IMAGE}} AS builder

WORKDIR /app
COPY . /app/env
WORKDIR /app/env

RUN if ! command -v uv >/dev/null 2>&1; then \\
        curl -LsSf https://astral.sh/uv/install.sh | sh && \\
        mv /root/.local/bin/uv /usr/local/bin/uv && \\
        mv /root/.local/bin/uvx /usr/local/bin/uvx; \\
    fi

RUN --mount=type=cache,target=/root/.cache/uv \\
    if [ -f uv.lock ]; then uv sync --frozen --no-editable; else uv sync --no-editable; fi

RUN mv /app/env/.venv /app/.venv

FROM ${{BASE_IMAGE}}

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/env /app/env
RUN ln -s /app/.venv /app/env/.venv

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH="/app/env:$PYTHONPATH"

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \\
    CMD curl -f http://localhost:{port}/health || exit 1

CMD ["sh", "-c", "cd /app/env && exec uvicorn server.app:app --host 0.0.0.0 --port {port}"]
"""


def _readme(pkg: str, prefix: str, world_name: str, task: str, world_file: str, tools: list[str], req: str,
            port: int) -> str:
    tool_list = ", ".join(f"`{t}`" for t in tools)
    return f"""---
title: {_yaml_str(world_name)}
emoji: 🧪
colorFrom: blue
colorTo: green
sdk: docker
pinned: false
app_port: {port}
base_path: /web
tags:
  - openenv
  - agentfixture
---

# {world_name}

A virtual world made with [agentfixture](https://github.com/kaykumar/agentfixture), served as an
[OpenEnv](https://github.com/meta-pytorch/OpenEnv) environment. Every service in it is simulated, so nothing an
agent does here reaches a real system. The world is described in `world/{world_file}`.

**Task:** {task}

## Actions, observations and reward

- `reset(seed=...)` starts a new run of the world and returns the task, every tool with its JSON schema, and
  notifications for what has happened so far.
- `step(CallToolAction(tool_name=..., arguments={{...}}))` calls one tool. The observation has the tool's
  `result` (or `is_error` and `error`), `notifications` for what other people did meanwhile, and the simulated
  `time`.
- The episode ends when the agent calls `{FINISH_TOOL}`, at the step limit, or at the world's time limit. The
  last step's reward is the share of the world's checks that passed; a failed critical check gives the lowest
  reward. Earlier steps get 0.

Tools: {tool_list}.

## Use it

```python
from {pkg} import {prefix}Env, {prefix}Action

with {prefix}Env(base_url="http://localhost:{port}").sync() as env:
    first = env.reset(seed=7).observation
    print(first.task, [t.name for t in first.tools])
    result = env.step({prefix}Action(tool_name="world_time", arguments={{}}))
    result = env.step({prefix}Action(tool_name="{FINISH_TOOL}", arguments={{}}))
    print(result.done, result.reward, result.observation.checks)
```

Any OpenEnv client works too (`MCPToolClient`, `GenericEnvClient`), and `/mcp` serves the tools over MCP.

## Run it locally

```bash
pip install "{req}"
uvicorn server.app:app --port {port}        # or: agentfixture openenv serve world/{world_file}
```

## Publish it

```bash
openenv validate . --level static --skip-build
openenv push
```
"""
