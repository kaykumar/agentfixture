"""Component SDK: everything a component author imports."""

from ..spec import Action, Event, ToolSpec, ViewSpec
from .component import Component, Resource, State, StateView, ToolError, tool
from .flavour import Flavour, ToolMap, flavour, from_mcp_schema
from .query import Query

__all__ = [
    "Action",
    "Component",
    "Event",
    "Flavour",
    "Query",
    "Resource",
    "State",
    "StateView",
    "ToolError",
    "ToolMap",
    "ToolSpec",
    "ViewSpec",
    "flavour",
    "from_mcp_schema",
    "tool",
]
