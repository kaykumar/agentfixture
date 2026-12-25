"""AutoGen (``autogen-agentchat``): ``AssistantAgent(..., tools=run.tools("autogen"))``.

Each tool is an ``autogen_core.tools.BaseTool`` that shows the model the tool's own JSON schema and sends the
model's arguments to the run untouched. Results and tool errors both come back as text.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from ._common import AgentTool, agent_tools


@lru_cache(maxsize=None)
def _tool_class() -> type:
    from autogen_core import CancellationToken
    from autogen_core.tools import BaseTool, ToolSchema
    from pydantic import BaseModel

    class AgentfixtureTool(BaseTool[BaseModel, str]):  # type: ignore[type-var, misc]
        """One tool of a live agentfixture run."""

        def __init__(self, tool: AgentTool) -> None:
            super().__init__(tool.model(), str, tool.name, tool.description)  # type: ignore[arg-type]
            self.tool = tool

        @property
        def schema(self) -> ToolSchema:
            s = self.tool.input_schema
            params: dict[str, Any] = {k: v for k, v in s.items() if k not in ("title", "description")}
            params.update(type="object", properties=dict(s.get("properties") or {}),
                          required=list(s.get("required") or []))
            return ToolSchema(name=self.name, description=self.description, parameters=params,  # type: ignore[typeddict-item]
                              strict=False)

        async def run(self, args: BaseModel, cancellation_token: CancellationToken) -> str:
            return await self.tool.acall(**args.model_dump(by_alias=True))

        async def run_json(self, args: Any, cancellation_token: CancellationToken, call_id: str | None = None) -> str:
            # The run validates the arguments itself and answers bad ones with an error the model can read.
            return await self.tool.acall(**dict(args or {}))

    return AgentfixtureTool


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """The run's tools as AutoGen tools."""
    if options:
        raise TypeError(f"run.tools('autogen') takes no options, got {sorted(options)}")
    cls = _tool_class()
    return [cls(t) for t in agent_tools(run, include_world_tools=include_world_tools)]
