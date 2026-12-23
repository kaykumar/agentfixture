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

from .env import Env, EnvBuilder, Run, ToolResult
from .guard import EgressBlocked, ProductionCredentialsError
from .humans import LLM, Human, Scripted, Silent
from .sdk import Component, Resource, State, ToolError, tool
from .spec import SPEC_VERSION, Action, Event

__version__ = "0.1.0a2"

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
