"""DSPy: ``run.tools("dspy")`` gives ``dspy.Tool`` objects.

    import dspy

    with env.run() as run:
        agent = dspy.ReAct("question -> answer", tools=run.tools("dspy"))

Each tool's ``args`` are the run's JSON schema per argument, converted the way DSPy converts MCP tools, so the
model sees the run's own argument names and DSPy checks arguments against that schema before calling.
"""

from __future__ import annotations

from typing import Any

from ._common import AgentTool, agent_tools


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """One ``dspy.Tool`` per tool in the run. ``options`` go to every ``dspy.Tool``."""
    return [dspy_tool(t, **options) for t in agent_tools(run, include_world_tools=include_world_tools)]


def dspy_tool(tool: AgentTool, **options: Any) -> Any:
    import dspy
    from dspy.adapters.types.tool import convert_input_schema_to_tool_args

    schema = {"type": "object", "properties": {}, **tool.input_schema}
    required = set(schema.get("required") or [])
    # DSPy treats an argument without a "default" as required when it declares the tool to a model.
    schema["properties"] = {
        k: v if k in required or not isinstance(v, dict) or "default" in v else {**v, "default": None}
        for k, v in schema["properties"].items()
    }
    args, arg_types, arg_desc = convert_input_schema_to_tool_args(schema)

    def func(**kwargs: Any) -> str:
        return tool(**kwargs)

    func.__name__ = tool.name
    func.__doc__ = tool.description
    return dspy.Tool(func, name=tool.name, desc=tool.description, args=args, arg_types=arg_types, arg_desc=arg_desc,
                     **options)
