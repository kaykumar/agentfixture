"""Find installed components (built-in and community) through the ``agentfixture.components`` entry point."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any

GROUP = "agentfixture.components"


@dataclass
class ComponentInfo:
    name: str
    target: str  # "module:attr"
    package: str
    summary: str
    loaded: Any = None
    error: str | None = None


def discover(load: bool = True) -> list[ComponentInfo]:
    found = []
    for ep in sorted(entry_points(group=GROUP), key=lambda e: e.name):
        dist = getattr(ep, "dist", None)
        info = ComponentInfo(ep.name, ep.value, dist.metadata["Name"] if dist else "?", "")
        if load:
            try:
                obj = ep.load()
                info.loaded = obj
                doc = inspect.getdoc(obj) or ""
                info.summary = getattr(obj, "summary", "") or doc.split("\n")[0]
            except Exception as e:  # a broken third-party package shouldn't break listing
                info.error = repr(e)
        found.append(info)
    return found


def get(name: str) -> Any:
    for info in discover():
        if info.name == name:
            if info.error:
                raise ImportError(f"Component {name!r} failed to load: {info.error}")
            return info.loaded
    raise LookupError(f"No installed component named {name!r}. Run `agentfixture components` to list them.")
