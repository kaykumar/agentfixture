"""LlamaIndex: ``run.tools("llamaindex")`` gives ``FunctionTool`` objects (llama-index-core).

    from llama_index.core.agent.workflow import FunctionAgent

    with env.run() as run:
        agent = FunctionAgent(tools=run.tools("llamaindex"), llm=llm)

Each tool has a sync and an async function and a ``fn_schema`` model whose JSON schema is the run's own, so the
model sees exactly the argument names the run validates.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from ._common import AgentTool, agent_tools


def tools(run: Any, *, include_world_tools: bool = True, **options: Any) -> list[Any]:
    """One ``FunctionTool`` per tool in the run. ``options`` go to every ``ToolMetadata`` (e.g. ``return_direct``)."""
    from llama_index.core.tools import FunctionTool, ToolMetadata

    out = []
    for t in agent_tools(run, include_world_tools=include_world_tools):
        model = schema_model(t)
        fn, afn = _functions(t, model)
        meta = ToolMetadata(name=t.name, description=t.description, fn_schema=model, **options)
        out.append(FunctionTool(fn=fn, async_fn=afn, metadata=meta))
    return out


def schema_model(tool: AgentTool) -> type[BaseModel]:
    """``tool.model()``, but its JSON schema is the run's exact input schema (LlamaIndex sends that to the model)."""
    base = tool.model()
    schema = {"type": "object", "properties": {}, **tool.input_schema}

    class Model(base):  # type: ignore[valid-type, misc]
        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return dict(schema)

    Model.__name__ = Model.__qualname__ = base.__name__
    Model.__doc__ = base.__doc__
    return Model


def _functions(tool: AgentTool, model: type[BaseModel]) -> tuple[Any, Any]:
    # Models send the schema's names. Someone calling with the model's Python field names (a property such as
    # "json" or "with-dash" becomes field_0) gets them mapped back.
    aliases = {name: f.alias for name, f in model.model_fields.items() if f.alias and f.alias != name}

    def wire(kwargs: dict[str, Any]) -> dict[str, Any]:
        return {aliases.get(k, k): v for k, v in kwargs.items()}

    def fn(**kwargs: Any) -> str:
        return tool(**wire(kwargs))

    async def afn(**kwargs: Any) -> str:
        return await tool.acall(**wire(kwargs))

    fn.__name__ = afn.__name__ = tool.name
    fn.__doc__ = afn.__doc__ = tool.description
    return fn, afn
