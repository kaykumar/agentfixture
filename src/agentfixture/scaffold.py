"""``agentfixture new component NAME``: a ready-to-publish component package."""

from __future__ import annotations

import re
from pathlib import Path

PYPROJECT = '''[build-system]
requires = ["hatchling>=1.27"]
build-backend = "hatchling.build"

[project]
name = "agentfixture-{name_dash}"
version = "0.1.0"
description = "A virtual {title} for agentfixture: test AI agents without touching the real {title}."
readme = "README.md"
requires-python = ">=3.10"
license = "Apache-2.0"
dependencies = ["agentfixture>=0.1.0a1"]

[project.optional-dependencies]
dev = ["pytest>=8"]

# This line is what makes `agentfixture components` find your component.
[project.entry-points."agentfixture.components"]
{name} = "agentfixture_{name}:{cls}"

[tool.hatch.build.targets.wheel]
packages = ["src/agentfixture_{name}"]
'''

INIT = '''"""A virtual {title} for agentfixture."""

from __future__ import annotations

from agentfixture.sdk import Component, Resource, State, ToolError, tool


class Item(Resource):
    """One record in the virtual {title}. Rename it and add the fields the real service has."""

    __table__ = "items"
    __prefix__ = "item"
    name: str
    status: str = "open"


class {cls}(Component):
    """A virtual {title}: replace this line with what the agent can do here."""

    name = "{name}"
    resources = [Item]
    examples = [("create_item", {{"name": "first"}}), ("list_items", {{}})]

    @tool
    def list_items(self, s: State, status: str | None = None) -> list[Item]:
        """List items, optionally only those with a given status."""
        return s.all(Item, status=status) if status else s.all(Item)

    @tool(mutating=True)
    def create_item(self, s: State, name: str) -> Item:
        """Create a new item."""
        if not name.strip():
            raise ToolError("invalid_name", "Name can't be empty.")
        return s.add(Item(name=name))

    @tool(mutating=True)
    def close_item(self, s: State, item_id: str) -> Item:
        """Close an item."""
        return s.update(s.require(Item, item_id), status="closed")
'''

TEST = '''from agentfixture import Env
from agentfixture.testkit import conformance

from agentfixture_{name} import {cls}


def test_conformance():
    conformance({cls}())


def test_create_and_list():
    env = Env.builder("test").with_({cls}()).build()
    with env.run() as run:
        run.call("{name}_create_item", {{"name": "hello"}})
        assert run["{name}"].items.where(name="hello").count() == 1
'''

README = '''# agentfixture-{name_dash}

A virtual {title} for [agentfixture](https://github.com/kaykumar/agentfixture), so you can test AI agents
without touching the real {title}.

```python
from agentfixture import Env
from agentfixture_{name} import {cls}

env = Env.builder("my-test").with_({cls}()).build()
with env.run() as run:
    print([t["name"] for t in run.tools()])
```

## Develop

```bash
pip install -e '.[dev]'
pytest
```
'''


def new_component(name: str, where: Path) -> Path:
    name = name.strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", name):
        raise ValueError("Name must start with a letter and use only letters, digits and underscores (2-31 chars)")
    name_dash = name.replace("_", "-")
    cls = "".join(p.capitalize() for p in name.split("_"))
    title = name.replace("_", " ").title()
    root = where / f"agentfixture-{name_dash}"
    if root.exists():
        raise FileExistsError(f"{root} already exists")
    fmt = dict(name=name, name_dash=name_dash, cls=cls, title=title)
    files = {
        "pyproject.toml": PYPROJECT,
        f"src/agentfixture_{name}/__init__.py": INIT,
        "tests/test_component.py": TEST,
        "README.md": README,
    }
    for rel, template in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template.format(**fmt))
    return root
