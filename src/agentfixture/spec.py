"""The component contract.

Everything a component author needs to know about agentfixture lives here. It is
kept small and stable on purpose: the core can change freely as long as this
module doesn't.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, runtime_checkable

SPEC_VERSION = "0.1"


@dataclass
class Action:
    """One entry in the run's action log: a single tool call by anyone, or (``kind="direct"``) a request agent code
    sent straight to an emulator, recorded by the adapter's proxy (see ``agentfixture.recorder``)."""

    seq: int
    t: float  # simulated seconds since the run started
    component: str
    op: str
    args: dict[str, Any]
    result: Any = None
    error: str | None = None
    mutating: bool = False
    actor: str = "agent"  # "agent", "human:<handle>", "system", "guard"
    kind: str = "tool"  # "tool" (tool calls and world events) or "direct" (recorded by an adapter's proxy)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ToolSpec:
    """A tool a component offers, as an agent sees it."""

    name: str
    description: str
    input_schema: dict[str, Any]
    mutating: bool = False
    risk: str | None = None


@dataclass
class Event:
    """Something that happened inside a component that people might react to.

    Data keys are readable as attributes: ``event.channel`` is ``event.data["channel"]``.
    """

    type: str
    component: str
    data: dict[str, Any]
    t: float
    actor: str

    def __getattr__(self, key: str) -> Any:
        data = self.__dict__.get("data")
        if data is not None and key in data:
            return data[key]
        raise AttributeError(key)


@dataclass
class ViewSpec:
    """How a viewer (Env Studio) should draw a component's state."""

    kind: str  # chat | inbox | ledger | table
    options: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ComponentProtocol(Protocol):
    """The low-level contract. Most authors subclass ``agentfixture.sdk.Component`` instead."""

    name: str

    def provision(self, ctx: Any) -> None: ...
    def tools(self) -> list[ToolSpec]: ...
    def call(self, tool: str, args: dict[str, Any] | None = None, actor: str = "agent") -> Any: ...
    def snapshot(self) -> str: ...
    def restore(self, snapshot_id: str) -> None: ...
    def dump(self) -> dict[str, Any]: ...
    def view(self) -> ViewSpec: ...


def actor_handle(actor: str) -> str:
    """``"human:priya"`` -> ``"priya"``; ``"agent"`` -> ``"agent"``."""
    return actor.split(":", 1)[1] if ":" in actor else actor
