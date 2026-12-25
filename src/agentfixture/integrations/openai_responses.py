"""OpenAI Responses API function tools: ``run.tools("openai-responses")``. No framework needed.

    tools = run.tools("openai-responses")
    response = client.responses.create(model=..., input=..., tools=tools)
    # for each function_call item: run.handle(item.name, json.loads(item.arguments)).content

Chat Completions tools are the built-in ``"openai"`` format.
"""

from __future__ import annotations

import copy
from typing import Any

from ._common import agent_tools


def tools(run: Any, *, include_world_tools: bool = True) -> list[dict[str, Any]]:
    """One ``{"type": "function", ...}`` dict per tool, with the run's own JSON schema.

    ``strict`` is ``False``: run schemas use optional fields and open objects, which strict mode rejects.
    """
    return [{"type": "function", "name": t.name, "description": t.description,
             "parameters": copy.deepcopy(t.input_schema), "strict": False}
            for t in agent_tools(run, include_world_tools=include_world_tools)]
