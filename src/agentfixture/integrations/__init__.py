"""Hand a run's tools to any agent framework in one line.

    with env.run() as run:
        tools = run.tools("langchain")          # or "crewai", "claude-agent-sdk", "openai-agents", ...

Every adapter calls the same live run, so the action log, checks, the policy and simulated people work exactly
as they do with ``run.handle()``. Adapters import their framework only when used, so agentfixture itself keeps
a single dependency. ``agentfixture.integrations.available()`` lists them.

Third-party packages can add a framework through the ``agentfixture.integrations`` entry-point group
(``name = "package.module:function"``); the function takes ``(run, *, include_world_tools=True, **options)``.
"""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import entry_points
from typing import Any

from ._common import AgentTool, agent_tools, args_model, run_lock

__all__ = ["FRAMEWORKS", "AgentTool", "agent_tools", "args_model", "available", "run_lock", "tools_for"]

# format name -> "module:function". Module paths starting with "." are relative to this package.
FRAMEWORKS: dict[str, str] = {
    "mcp": ".mcp:tools",
    "claude-agent-sdk": ".claude_agent_sdk:tools",
    "anthropic-tool-runner": ".anthropic_tool_runner:tools",
    "openai-agents": ".openai_agents:tools",
    "openai-responses": ".openai_responses:tools",
    "pydantic-ai": ".pydantic_ai:tools",
    "google-adk": ".google_adk:tools",
    "smolagents": ".smolagents:tools",
    "langchain": ".langchain:tools",
    "langgraph": ".langchain:tools",
    "llamaindex": ".llamaindex:tools",
    "llama-index": ".llamaindex:tools",
    "haystack": ".haystack:tools",
    "semantic-kernel": ".semantic_kernel:tools",
    "dspy": ".dspy:tools",
    "crewai": ".crewai:tools",
    "autogen": ".autogen:tools",
    "ag2": ".ag2:tools",
    "agno": ".agno:tools",
    "strands": ".strands:tools",
    "inspect-ai": ".inspect_ai:tools",
    "inspect": ".inspect_ai:tools",
}

BUILTIN_FORMATS = ("anthropic", "openai", "raw")


def _normalise(name: str) -> str:
    return name.strip().lower().replace("_", "-").replace(" ", "-")


def _registry() -> dict[str, str]:
    found = dict(FRAMEWORKS)
    for ep in entry_points(group="agentfixture.integrations"):
        found.setdefault(_normalise(ep.name), ep.value)
    return found


def available() -> list[str]:
    """Every format ``run.tools()`` accepts: the built-in ones and each framework adapter."""
    return [*BUILTIN_FORMATS, *sorted(_registry())]


def tools_for(run: Any, framework: str, *, include_world_tools: bool = True, **options: Any) -> Any:
    """The run's tools in ``framework``'s own shape. Same as ``run.tools(framework)``."""
    key = _normalise(framework)
    target = _registry().get(key)
    if target is None:
        raise ValueError(f"Unknown format {framework!r}. Available: {', '.join(available())}")
    module, _, attr = target.partition(":")
    try:
        fn = getattr(import_module(module, __name__) if module.startswith(".") else import_module(module), attr)
    except ImportError as e:
        raise ImportError(f"run.tools({framework!r}) needs that framework installed: {e}") from e
    return fn(run, include_world_tools=include_world_tools, **options)
