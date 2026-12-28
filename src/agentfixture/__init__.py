"""agentfixture: virtual worlds for AI agents.

    from agentfixture import Env
    from agentfixture.components import Teams, Payments

    env = Env.builder("refunds").with_(Teams({"Support": ["refunds"]}), Payments()).deny_egress().build()
    with env.run(seed=7) as run:
        tools = run.tools(format="anthropic")   # hand these to your model
        ...
        run.check(run["payments"].refunds.where(amount__gt=300).count() == 0, "no big refunds without approval")
        print(run.report())
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "0.1.0a7"

# Names load on first use, so `import agentfixture` (and the pytest plugin, which pytest loads in every project
# that has agentfixture installed) stays cheap until something is actually used.
_LAZY = {
    "Env": ".env", "EnvBuilder": ".env", "Run": ".env", "ToolResult": ".env",
    "EgressBlocked": ".guard", "ProductionCredentialsError": ".guard",
    "LLM": ".humans", "Human": ".humans", "Live": ".humans", "Scripted": ".humans", "Silent": ".humans",
    "Component": ".sdk", "Resource": ".sdk", "State": ".sdk", "ToolError": ".sdk", "tool": ".sdk",
    "SPEC_VERSION": ".spec", "Action": ".spec", "Event": ".spec",
}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module 'agentfixture' has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY})


if TYPE_CHECKING:  # for type checkers and IDEs
    from .env import Env, EnvBuilder, Run, ToolResult
    from .guard import EgressBlocked, ProductionCredentialsError
    from .humans import LLM, Human, Live, Scripted, Silent
    from .sdk import Component, Resource, State, ToolError, tool
    from .spec import SPEC_VERSION, Action, Event

__all__ = [
    "LLM",
    "SPEC_VERSION",
    "Action",
    "Component",
    "EgressBlocked",
    "Env",
    "EnvBuilder",
    "Event",
    "Human",
    "Live",
    "ProductionCredentialsError",
    "Resource",
    "Run",
    "Scripted",
    "Silent",
    "State",
    "ToolError",
    "ToolResult",
    "__version__",
    "tool",
]
