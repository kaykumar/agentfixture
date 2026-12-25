"""Agno: ``Agent(model=..., tools=run.tools("agno"))``.

Each tool is an ``agno.tools.Function`` with the tool's own JSON schema as its parameters. The model's arguments
go to the run untouched, and results and tool errors both come back as text.
"""

from __future__ import annotations

from typing import Any, Callable

from ._common import AgentTool, agent_tools


def _entrypoint(tool: AgentTool) -> Callable[..., str]:
    # Only **kwargs: Agno injects agent, team, run_context... into parameters with those names.
    def call(**kwargs: Any) -> str:
        return tool(**kwargs)

    call.__name__, call.__doc__ = tool.name, tool.description
    return call


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """The run's tools as Agno functions. ``options`` go to each ``Function``, e.g. ``requires_confirmation=True``."""
    from agno.tools import Function

    return [Function(name=t.name, description=t.description, parameters=dict(t.input_schema),
                     entrypoint=_entrypoint(t), skip_entrypoint_processing=True, **options)
            for t in agent_tools(run, include_world_tools=include_world_tools)]
