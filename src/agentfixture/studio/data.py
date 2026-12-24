"""Run data for Env Studio: read saved runs, turn live runs into the same shape, and build the page.

Studio only ever sees what a saved run contains: a header line, then actions, checks and
findings. The page rebuilds each component's state from the actions' arguments and results.
"""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

if TYPE_CHECKING:
    from ..env import Run
    from ..spec import Action

DATA_MARKER = '<script id="run-data" type="application/json">null</script>'


def page_template() -> str:
    """The Studio page as shipped in the package (no run embedded)."""
    return resources.files("agentfixture.studio").joinpath("static/index.html").read_text(encoding="utf-8")


def load_run(path: str | Path) -> dict[str, Any]:
    """Read a run saved with ``run.save()`` into Studio's data shape.

    Returns ``{"header", "actions", "checks", "findings", "live", "done", "source"}``.
    Raises ``ValueError`` if the file isn't a saved run.
    """
    p = Path(path)
    header: dict[str, Any] | None = None
    actions: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    with p.open(encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"{p}: line {n} is not valid JSON ({e.msg})") from None
            if not isinstance(row, dict):
                raise ValueError(f"{p}: line {n} is not a JSON object")
            kind = row.pop("type", None)
            if kind == "run" and header is None:
                header = row
            elif kind == "action":
                actions.append(row)
            elif kind == "check":
                checks.append(row)
            elif kind == "finding":
                findings.append(row)
    if header is None:
        raise ValueError(f"{p} is not a saved agentfixture run (no header line). Save one with run.save(path).")
    return {"header": header, "actions": actions, "checks": checks, "findings": findings,
            "live": False, "done": True, "source": p.name}


def run_header(run: Run) -> dict[str, Any]:
    """The same header ``run.save()`` writes, built from a live run."""
    return {
        "env": run.env.name,
        "seed": run.seed,
        "started_at": run.env.start.isoformat(),
        "elapsed": run.clock.now,
        "components": {n: c.view().kind for n, c in run.components.items()},
        "modes": {n: getattr(c, "mode", "sim") for n, c in run.components.items()},
        "people": {h: dict(vars(x)) for h, x in run.people.items()},
    }


def action_dict(a: Action) -> dict[str, Any]:
    """An action as plain JSON data, the way ``run.save()`` writes it."""
    return jsonable(a.to_dict())


def jsonable(value: Any) -> Any:
    return json.loads(json.dumps(to_jsonable_python(value, fallback=str), default=str))


def embed(data: dict[str, Any]) -> str:
    """JSON that is safe inside a ``<script>`` element."""
    text = json.dumps(data, default=str)
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def render_html(data: dict[str, Any] | None) -> str:
    """The Studio page with ``data`` embedded, as one self-contained HTML document."""
    page = page_template()
    if data is None:
        return page
    return page.replace(DATA_MARKER, f'<script id="run-data" type="application/json">{embed(data)}</script>', 1)


def write_html(run_path: str | Path, out: str | Path) -> Path:
    """Write one self-contained HTML file that replays the saved run at ``run_path``."""
    o = Path(out)
    o.write_text(render_html(load_run(run_path)), encoding="utf-8")
    return o
