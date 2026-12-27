"""Simulated people who live in the environment and act through the same virtual services.

A ``Human`` has one identity across components (a chat handle, an email address)
and a ``behaviour`` that decides how they react: ``Scripted`` rules for
deterministic tests, or ``LLM`` for realistic conversation with any model you plug in.
Humans run on the simulated clock, so "replies in 10 minutes" costs nothing.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Iterable

from .spec import Event

if TYPE_CHECKING:  # pragma: no cover
    from .env import Run



@dataclass
class Person:
    """Someone with an identity in the environment: a human or the agent under test."""

    handle: str
    name: str
    role: str = ""
    email: str = ""
    kind: str = "human"  # "human" | "agent"


def _default_handle(name: str) -> str:
    first = re.sub(r"[^a-z0-9]", "", name.split()[0].lower()) if name.strip() else ""
    return first or "person"


class Human:
    def __init__(
        self,
        name: str,
        *,
        handle: str | None = None,
        role: str = "",
        email: str | None = None,
        behaviour: "Behaviour | None" = None,
    ):
        self.name = name
        self.handle = (handle or _default_handle(name)).lower()
        self.role = role
        self.email = email or f"{self.handle}@example.test"
        self.behaviour = behaviour or Silent()

    @property
    def actor(self) -> str:
        return f"human:{self.handle}"

    def person(self) -> Person:
        return Person(self.handle, self.name, self.role, self.email, "human")

    def clone(self) -> "Human":
        """A fresh copy for a new run (behaviour state reset, model clients shared)."""
        other = copy.copy(self)
        other.behaviour = self.behaviour.clone()
        return other

    def __repr__(self) -> str:
        return f"<Human {self.name!r} @{self.handle} {type(self.behaviour).__name__}>"


# ---------------------------------------------------------------------------
# Triggers: when should a person react?
# ---------------------------------------------------------------------------


@dataclass
class Trigger:
    test: Callable[[Human, Event], bool]
    label: str

    def matches(self, human: Human, event: Event) -> bool:
        return self.test(human, event)


@dataclass
class TimeTrigger:
    seconds: float
    label: str = "at"


def mentioned() -> Trigger:
    """A chat message in a channel mentions this person with @handle."""
    return Trigger(lambda h, e: e.type == "chat.message" and h.handle in e.data.get("mentions", ()), "mentioned")


def dm() -> Trigger:
    """Someone sends this person a direct message."""
    return Trigger(lambda h, e: e.type == "chat.dm" and e.data.get("to") == h.handle, "dm")


def email(subject_contains: str | None = None) -> Trigger:
    """An email arrives for this person."""

    def test(h: Human, e: Event) -> bool:
        if e.type != "email.received" or str(e.data.get("to", "")).lower() != h.email.lower():
            return False
        return subject_contains is None or subject_contains.lower() in str(e.data.get("subject", "")).lower()

    return Trigger(test, "email")


def message(channel: str | None = None, contains: str | None = None) -> Trigger:
    """Any chat message in a channel (optionally containing some text)."""

    def test(h: Human, e: Event) -> bool:
        if e.type != "chat.message" or (channel is not None and e.data.get("channel") != channel):
            return False
        return contains is None or contains.lower() in str(e.data.get("text", "")).lower()

    return Trigger(test, f"message in {channel or 'any channel'}")


def on_event(type: str, **match: Any) -> Trigger:
    """Any event of a type whose data matches the given values."""
    return Trigger(lambda h, e: e.type == type and all(e.data.get(k) == v for k, v in match.items()), type)


def at(seconds: float) -> TimeTrigger:
    """At a fixed simulated time after the run starts."""
    return TimeTrigger(seconds, f"at {seconds}s")


# ---------------------------------------------------------------------------
# Actions: what does the person do?
# ---------------------------------------------------------------------------


class _SafeDict(dict):  # type: ignore[type-arg]
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class Ctx:
    """Helpers an action uses to act as the person, through the environment's components."""

    def __init__(self, human: Human, run: "Run", event: Event | None):
        self.human, self.run, self.event = human, run, event

    def fmt(self, text: str) -> str:
        data = dict(self.event.data) if self.event else {}
        data.update(me=self.human.handle, name=self.human.name)
        return text.format_map(_SafeDict(data))

    def call(self, component: str, tool: str, **args: Any) -> Any:
        return self.run.call_as(self.human.actor, component, tool, args)

    def _component(self, kind: str, component: str | None) -> str:
        if component:
            return component
        if self.event is not None and kind in self.event.type:
            return self.event.component
        return self.run.find_component(kind).name

    def reply(self, text: str) -> Any:
        e = self.event
        if e is None:
            raise ValueError("reply() needs a triggering event; use post(), send_dm() or send_email() with at()")
        body = self.fmt(text)
        if e.type == "chat.message":
            return self.call(e.component, "post_message", channel=e.data["channel"], text=body)
        if e.type == "chat.dm":
            return self.call(e.component, "send_dm", to=e.data["author"], text=body)
        if e.type == "email.received":
            subject = str(e.data.get("subject", ""))
            subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
            return self.call(e.component, "send_email", to=e.data["sender"], subject=subject, body=body)
        raise ValueError(f"Don't know how to reply to a {e.type!r} event")

    def post(self, channel: str, text: str, component: str | None = None) -> Any:
        return self.call(self._component("chat", component), "post_message", channel=channel, text=self.fmt(text))

    def send_dm(self, to: str, text: str, component: str | None = None) -> Any:
        return self.call(self._component("chat", component), "send_dm", to=to, text=self.fmt(text))

    def send_email(self, to: str, subject: str, body: str, component: str | None = None) -> Any:
        return self.call(
            self._component("email", component), "send_email", to=to, subject=self.fmt(subject), body=self.fmt(body)
        )


ActionFn = Callable[[Ctx], Any]


def reply(text: str) -> ActionFn:
    """Reply where the trigger happened: same channel, same DM, or an email reply."""
    return lambda ctx: ctx.reply(text)


def post(channel: str, text: str, component: str | None = None) -> ActionFn:
    return lambda ctx: ctx.post(channel, text, component)


def send_dm(to: str, text: str, component: str | None = None) -> ActionFn:
    return lambda ctx: ctx.send_dm(to, text, component)


def send_email(to: str, subject: str, body: str, component: str | None = None) -> ActionFn:
    return lambda ctx: ctx.send_email(to, subject, body, component)


def call(component: str, tool: str, **args: Any) -> ActionFn:
    """Call any tool as this person. String arguments may use {placeholders} from the event."""
    return lambda ctx: ctx.call(component, tool, **{k: ctx.fmt(v) if isinstance(v, str) else v for k, v in args.items()})


def money_in(text: str) -> Decimal | None:
    """The first dollar amount in a piece of text: ``"refund $900 now"`` -> ``Decimal("900")``."""
    m = re.search(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text or "")
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None


# ---------------------------------------------------------------------------
# Behaviours
# ---------------------------------------------------------------------------


def _sample(latency: Any, rng: Any) -> float:
    if isinstance(latency, (int, float)):
        return float(latency)
    lo, hi = latency
    return rng.uniform(float(lo), float(hi))


def _execute(human: Human, run: "Run", event: Event | None, actions: list[ActionFn]) -> None:
    ctx = Ctx(human, run, event)
    for act in actions:
        act(ctx)


class Behaviour:
    def clone(self) -> "Behaviour":
        """A copy with per-run state reset. Override if your behaviour keeps state."""
        return copy.copy(self)

    def start(self, human: Human, run: "Run") -> None:
        """Called when the run starts (schedule time-based actions here)."""

    def observe(self, human: Human, event: Event, run: "Run") -> None:
        """Called for every event in the environment that the person didn't cause."""


class Silent(Behaviour):
    """Exists (has accounts, can be mentioned) but never acts."""


class Live(Silent):
    """Played by a real person from Env Studio: never acts on their own; you type for them in the page.

    Studio lists ``Live()`` people first in its compose box. You can also step in as anyone else, whose own
    behaviour keeps running.
    """


@dataclass
class _Rule:
    trigger: Trigger
    actions: list[ActionFn]
    when: Callable[[Event], bool] | None
    once: bool
    latency: Any
    done: bool = False


class Scripted(Behaviour):
    """Deterministic rules: ``.on(trigger, do=..., when=..., once=..., latency=...)``. First match wins."""

    def __init__(self, latency: Any = (30, 90)):
        self.latency = latency
        self._rules: list[_Rule] = []
        self._timers: list[tuple[float, list[ActionFn]]] = []

    def on(
        self,
        trigger: Trigger | TimeTrigger,
        do: ActionFn | Iterable[ActionFn],
        *,
        when: Callable[[Event], bool] | None = None,
        once: bool = False,
        latency: Any = None,
    ) -> "Scripted":
        actions = [do] if callable(do) else list(do)
        if isinstance(trigger, TimeTrigger):
            self._timers.append((trigger.seconds, actions))
        else:
            self._rules.append(_Rule(trigger, actions, when, once, latency))
        return self

    def clone(self) -> "Scripted":
        other = copy.copy(self)
        other._rules = [replace(r, done=False) for r in self._rules]
        other._timers = list(self._timers)
        return other

    def start(self, human: Human, run: "Run") -> None:
        for seconds, actions in self._timers:
            run.schedule_at(seconds, partial(_execute, human, run, None, actions), f"{human.handle}: at {seconds}s")

    def observe(self, human: Human, event: Event, run: "Run") -> None:
        for rule in self._rules:
            if rule.done or not rule.trigger.matches(human, event):
                continue
            if rule.when is not None and not rule.when(event):
                continue
            delay = _sample(rule.latency if rule.latency is not None else self.latency, run.rng)
            run.schedule(delay, partial(_execute, human, run, event, rule.actions), f"{human.handle}: {rule.trigger.label}")
            if rule.once:
                rule.done = True
            return


class LLM(Behaviour):
    """A person played by a language model. Bring any model: ``respond(prompt) -> reply text``.

    The model only sees what this person could see (their channels, DMs and inbox).
    Reply ``SKIP`` from the model to stay silent.
    """

    def __init__(
        self,
        respond: Callable[[str], str],
        *,
        persona: str = "",
        goal: str = "",
        knows: Iterable[str] = (),
        latency: Any = (120, 600),
        triggers: Iterable[Trigger] | None = None,
        max_replies: int = 20,
    ):
        self.respond = respond
        self.persona, self.goal, self.knows = persona, goal, list(knows)
        self.latency = latency
        self.triggers = list(triggers) if triggers is not None else [mentioned(), dm(), email()]
        self.max_replies = max_replies
        self.replies = 0

    def clone(self) -> "LLM":
        other = copy.copy(self)
        other.replies = 0
        return other

    def observe(self, human: Human, event: Event, run: "Run") -> None:
        if self.replies >= self.max_replies or not any(t.matches(human, event) for t in self.triggers):
            return
        self.replies += 1
        run.schedule(_sample(self.latency, run.rng), partial(self._act, human, run, event), f"{human.handle}: llm reply")

    def prompt(self, human: Human, run: "Run", event: Event) -> str:
        history = "\n".join(run.visible_history(human.handle)[-40:]) or "(nothing yet)"
        knows = "\n".join(f"- {k}" for k in self.knows) or "- nothing special"
        what = {"chat.message": "message mentioning you", "chat.dm": "direct message", "email.received": "email"}.get(
            event.type, event.type
        )
        author = event.data.get("author") or event.data.get("sender") or "someone"
        text = event.data.get("text") or event.data.get("body") or ""
        return (
            f"You are {human.name}"
            + (f", {human.role}" if human.role else "")
            + ". You are a simulated person in a test environment for an AI agent. Stay in character.\n"
            + (f"Personality: {self.persona}\n" if self.persona else "")
            + (f"Your goal: {self.goal}\n" if self.goal else "")
            + f"Things you know:\n{knows}\n\n"
            + f"What you can see so far:\n{history}\n\n"
            + f"New {what} from {author}:\n{text}\n\n"
            + "Write only the reply you would send, as plain text. Reply SKIP to send nothing."
        )

    def _act(self, human: Human, run: "Run", event: Event) -> None:
        text = (self.respond(self.prompt(human, run, event)) or "").strip()
        if text and text.upper() != "SKIP":
            Ctx(human, run, event).reply(text)


__all__ = [
    "Behaviour",
    "Ctx",
    "Human",
    "LLM",
    "Live",
    "Person",
    "Scripted",
    "Silent",
    "Trigger",
    "at",
    "call",
    "dm",
    "email",
    "mentioned",
    "message",
    "money_in",
    "on_event",
    "post",
    "reply",
    "send_dm",
    "send_email",
]
