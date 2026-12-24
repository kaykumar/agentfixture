"""``agentfixture demo --studio``: the demo run with a live Env Studio page attached."""

from __future__ import annotations

import time
import webbrowser
from typing import Any, Callable

from .server import Studio


def run_demo_live(
    seed: int = 7,
    *,
    port: int = 0,
    open_browser: bool = True,
    pace: float | None = None,
    wait_for_page: float = 10.0,
    say: Callable[[str], Any] | None = print,
    log: Callable[[str], Any] = print,
) -> tuple[Any, Studio]:
    """Run the demo while Studio streams it. Returns ``(run, studio)``; the caller closes the studio.

    With a page connected, each action is followed by ``pace`` real seconds (default 0.35) so you
    can watch the run unfold. With no page connected the run goes at full speed.
    """
    from ..demo import add_checks, build_env, scripted_agent

    env = build_env()
    run = env.run(seed=seed)
    studio = Studio.attach(run, port=port)
    log(f"Env Studio: {studio.url}")
    if open_browser:
        webbrowser.open(studio.url)
        if not studio.wait_for_client(wait_for_page):
            log("No browser connected yet; running anyway. Open the link above to see the run.")
    delay = 0.35 if pace is None else max(0.0, pace)

    def pace_listener(a: Any) -> None:
        if delay and studio.clients and a.actor != "system":
            time.sleep(delay)

    run.listeners.append(pace_listener)
    try:
        with run:
            scripted_agent(run, say=(lambda m: say(f"  · {m}")) if say else None)
            run.run_until_idle()
            add_checks(run)
            studio.finish()
    finally:
        run.listeners.remove(pace_listener)
    return run, studio
