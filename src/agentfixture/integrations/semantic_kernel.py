"""Semantic Kernel: ``run.tools("semantic-kernel")`` gives one ``KernelPlugin`` holding a function per tool.

    from semantic_kernel import Kernel

    with env.run() as run:
        kernel = Kernel()
        kernel.add_plugin(run.tools("semantic-kernel"))

Each function's parameters carry the run's JSON schema for that argument (``schema_data``), which is what Semantic
Kernel sends to the model for function calling. The plugin is named ``agentfixture`` unless you pass
``plugin_name=...``, so the model sees names like ``agentfixture-payments_get_charge``.
"""

from __future__ import annotations

import re
from typing import Any

from ._common import AgentTool, agent_tools

# Semantic Kernel fills parameters with these names itself (the kernel, the AI service...), never from arguments.
_SK_INJECTED = {"kernel", "service", "execution_settings", "arguments"}
_PY_TYPES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "array": "list",
             "object": "dict"}


def tools(run: Any, *, include_world_tools: bool = True, plugin_name: str = "agentfixture",
          description: str | None = None, **options: Any) -> Any:
    """A ``KernelPlugin`` with one function per tool in the run.

    ``options`` go to every ``KernelFunctionFromMethod`` (e.g. ``additional_metadata``).
    """
    from semantic_kernel.functions import KernelPlugin

    functions = [kernel_function(t, plugin_name, **options)
                 for t in agent_tools(run, include_world_tools=include_world_tools)]
    return KernelPlugin(name=plugin_name, description=description or "Tools of an agentfixture virtual world.",
                        functions=functions)


def kernel_function(tool: AgentTool, plugin_name: str = "agentfixture", **options: Any) -> Any:
    """One tool as a ``KernelFunctionFromMethod`` whose parameter metadata comes from the tool's input schema."""
    from semantic_kernel.functions import KernelFunctionFromMethod, KernelParameterMetadata
    from semantic_kernel.functions import kernel_function as decorate
    from semantic_kernel.utils.validation import FUNCTION_PARAM_NAME_REGEX  # older releases reject dashes

    props = tool.input_schema.get("properties") or {}
    required = set(tool.input_schema.get("required") or [])
    names = _param_names(list(props), FUNCTION_PARAM_NAME_REGEX)
    original = {safe: prop for prop, safe in names.items()}

    async def method(**kwargs: Any) -> str:
        return await tool.acall(**{original.get(k, k): v for k, v in kwargs.items()})

    method.__name__ = tool.name
    decorate(method, name=tool.name, description=tool.description)
    params = []
    for prop, sub in props.items():
        sub = sub if isinstance(sub, dict) else {}
        kind = sub.get("type")
        params.append(KernelParameterMetadata(
            name=names[prop], description=sub.get("description"), default_value=sub.get("default"),
            type=_PY_TYPES.get(kind, "object") if isinstance(kind, str) else "object",
            is_required=prop in required, schema_data=sub, type_object=None,
        ))
    return KernelFunctionFromMethod(method=method, plugin_name=plugin_name, parameters=params, **options)


def _param_names(props: list[str], pattern: str) -> dict[str, str]:
    """Each property's parameter name: its own, unless Semantic Kernel can't take it (it must match ``pattern``, and
    not be a name Semantic Kernel fills in itself), in which case a close safe one."""
    out: dict[str, str] = {}
    taken = set(props)
    for prop in props:
        safe = prop if re.fullmatch(pattern, prop) else re.sub(r"[^0-9A-Za-z_]", "_", prop) or "arg"
        if safe in _SK_INJECTED:
            safe += "_"
        if safe != prop:
            while safe in taken:
                safe += "_"
            taken.add(safe)
        out[prop] = safe
    return out
