"""Component SDK: everything a component author imports."""

from ..spec import Action, Event, ToolSpec, ViewSpec
from .component import Component, Resource, State, StateView, ToolError, tool
from .flavour import Flavour, ToolMap, flavour, from_mcp_schema
from .query import Query
from .vendor import (
    IdKind,
    IdRequest,
    ResultMap,
    ShapeContext,
    VendorErrors,
    VendorShape,
    guid,
    prefixed,
    salesforce_id,
    slack_style_id,
)

__all__ = [
    "Action",
    "Component",
    "Event",
    "Flavour",
    "IdKind",
    "IdRequest",
    "Query",
    "Resource",
    "ResultMap",
    "ShapeContext",
    "State",
    "StateView",
    "ToolError",
    "ToolMap",
    "ToolSpec",
    "VendorErrors",
    "VendorShape",
    "ViewSpec",
    "flavour",
    "from_mcp_schema",
    "guid",
    "prefixed",
    "salesforce_id",
    "slack_style_id",
    "tool",
]
