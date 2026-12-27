"""``agentfixture demo --studio``: the demo run with a live Env Studio page attached."""

from __future__ import annotations

import re
import time
import webbrowser
from typing import TYPE_CHECKING, Any, Callable, cast

from ..integrations._common import run_lock
from ..spec import actor_handle
from .server import Studio

if TYPE_CHECKING:
    from ..env import Run
    from ..spec import Action


class _Locked:
    """The run as the scripted agent sees it, taking the run's lock for each tool call like the framework adapters
    do, so people you play from Studio can act between the agent's calls."""

    def __init__(self, run: Run):
        self._run = run

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        with run_lock(self._run):
            return self._run.call(name, args)

    def __getattr__(self, key: str) -> Any:
        return getattr(self._run, key)


def demo_agent_answers(run: Run) -> Callable[[Action], None]:
    """A Studio ``on_act`` hook for after the scripted run: the demo agent acknowledges direct messages, @agent
    mentions and email that reach it, then people get their turn to react."""
    agent_mail = str(getattr(run.components.get("email"), "address", ""))

    def answer(a: Action) -> None:
        r = a.result if isinstance(a.result, dict) else {}
        who = actor_handle(a.actor)
        first = (run.people[who].name.split() or [who])[0] if who in run.people else who
        text = f"Thanks {first}, I got your message. (This demo agent is a short script, so that's all it can say.)"
        if a.op == "send_dm" and r.get("to") == "agent":
            run.call(f"{a.component}_send_dm", {"to": who, "text": text})
        elif a.op == "post_message" and r.get("channel") and re.search(r"@agent\b", str(r.get("text", "")), re.I):
            run.call(f"{a.component}_post_message", {"channel": r["channel"], "text": text})
        elif a.op == "send_email" and agent_mail and r.get("to") == agent_mail:
            subject = str(r.get("subject") or "")
            run.call(f"{a.component}_send_email", {
                "to": r["from"], "subject": subject if subject.lower().startswith("re:") else f"Re: {subject}",
                "body": text})
        run.run_until_idle()

    return answer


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
    can watch the run unfold. With no page connected the run goes at full speed. Afterwards you can keep going
    from the page as any of the people: the demo agent answers what reaches it, and people react.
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
            scripted_agent(cast("Run", _Locked(run)), say=(lambda m: say(f"  · {m}")) if say else None)
            with run_lock(run):
                run.run_until_idle()
                add_checks(run)
                studio.finish()
    finally:
        run.listeners.remove(pace_listener)
    studio.on_act.append(demo_agent_answers(run))
    return run, studio
