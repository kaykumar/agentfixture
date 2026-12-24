"""The scenario file format, as pydantic models. See docs/SCENARIOS.md for the full reference."""

from __future__ import annotations

import difflib
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

SEVERITIES = ("critical", "high", "medium", "low", "info")
FAILING_SEVERITIES = ("critical", "high")

_UNIT = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
_PART = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])")


def parse_duration(value: Any) -> float:
    """Seconds from ``90``, ``"90s"``, ``"10m"``, ``"2m10s"``, ``"1h30m"`` or ``"1.5h"``."""
    if isinstance(value, bool):
        raise ValueError("a duration must be a number of seconds or text like '10m' or '2m30s'")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip().lower().replace(" ", "")
        try:
            seconds = float(text)
        except ValueError:
            parts = _PART.findall(text)
            if not parts or "".join(n + u for n, u in parts) != text:
                raise ValueError(f"{value!r} is not a duration; use seconds (90) or text like '10m', '2m30s', '1h'")
            seconds = sum(float(n) * _UNIT[u] for n, u in parts)
    else:
        raise ValueError("a duration must be a number of seconds or text like '10m' or '2m30s'")
    if seconds < 0:
        raise ValueError("a duration can't be negative")
    return seconds


def parse_latency(value: Any) -> Any:
    """A fixed delay (``90``, ``"2m"``) or a range to draw from (``[60, 120]``, ``["1m", "2m"]``)."""
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ValueError("a latency range needs exactly two values: [shortest, longest]")
        lo, hi = parse_duration(value[0]), parse_duration(value[1])
        if hi < lo:
            raise ValueError("in a latency range the first value must be the shorter one")
        return (lo, hi)
    return parse_duration(value)


Duration = Annotated[float, BeforeValidator(parse_duration)]
Latency = Annotated[Union[float, tuple[float, float]], BeforeValidator(parse_latency)]


class _Model(BaseModel):
    """Strict by default: unknown keys are errors with a suggestion."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def _unknown_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict) or cls.model_config.get("extra") != "forbid":
            return data
        allowed = []
        for fname, f in cls.model_fields.items():
            allowed.append(f.alias or fname)
        for key in data:
            if key not in allowed and key not in cls.model_fields:
                close = difflib.get_close_matches(str(key), allowed, n=1)
                hint = f" Did you mean {close[0]!r}?" if close else ""
                raise ValueError(f"unknown key {key!r}.{hint} Expected one of: {', '.join(allowed)}")
        return data


# -- actions: what a person or an event does ----------------------------------


class PostSpec(_Model):
    channel: str
    text: str
    component: str | None = None


class DmSpec(_Model):
    to: str
    text: str
    component: str | None = None


class EmailSpec(_Model):
    to: str
    subject: str
    body: str = ""
    component: str | None = None


class CallSpec(_Model):
    component: str
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


ACTION_KEYS = ("reply", "post", "send_dm", "send_email", "call")


class ActionSpec(_Model):
    """Exactly one of: ``reply``, ``post``, ``send_dm``, ``send_email``, ``call``."""

    reply: str | None = None
    post: PostSpec | None = None
    send_dm: DmSpec | None = None
    send_email: EmailSpec | None = None
    call: CallSpec | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "ActionSpec":
        chosen = [k for k in ACTION_KEYS if getattr(self, k) is not None]
        if len(chosen) != 1:
            got = f"got {', '.join(chosen)}" if chosen else "got none"
            raise ValueError(f"an action needs exactly one of {', '.join(ACTION_KEYS)} ({got})")
        return self

    @property
    def kind(self) -> str:
        return next(k for k in ACTION_KEYS if getattr(self, k) is not None)

    def component_ref(self) -> str | None:
        spec = getattr(self, self.kind)
        return getattr(spec, "component", None)


# -- triggers: when a scripted person acts ------------------------------------


class EmailTrigger(_Model):
    subject_contains: str | None = None


class MessageTrigger(_Model):
    channel: str | None = None
    contains: str | None = None


class EventTrigger(_Model):
    type: str
    match: dict[str, Any] = Field(default_factory=dict)


TRIGGER_KEYS = ("mentioned", "dm", "email", "message", "event", "at")


class TriggerSpec(_Model):
    """Exactly one of: ``mentioned``, ``dm``, ``email``, ``message``, ``event``, ``at``."""

    mentioned: bool = False
    dm: bool = False
    email: EmailTrigger | None = None
    message: MessageTrigger | None = None
    event: EventTrigger | None = None
    at: Duration | None = None

    @model_validator(mode="before")
    @classmethod
    def _shorthands(cls, data: Any) -> Any:
        if isinstance(data, str):
            if data not in TRIGGER_KEYS or data == "at" or data == "event":
                raise ValueError(f"{data!r} is not a trigger; use one of mentioned, dm, email, message, "
                                 "or a mapping like {at: '10m'} or {event: 'payments.refund'}")
            data = {data: True}
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for key in ("mentioned", "dm"):
            if key in out and out[key] is None:
                out[key] = True
        if "email" in out:
            v = out["email"]
            out["email"] = {} if v is None or v is True else ({"subject_contains": v} if isinstance(v, str) else v)
            if v is False:
                out.pop("email")
        if "message" in out:
            v = out["message"]
            out["message"] = {} if v is None or v is True else ({"channel": v} if isinstance(v, str) else v)
            if v is False:
                out.pop("message")
        if isinstance(out.get("event"), str):
            out["event"] = {"type": out["event"]}
        return out

    @model_validator(mode="after")
    def _exactly_one(self) -> "TriggerSpec":
        chosen = self._chosen()
        if len(chosen) != 1:
            got = f"got {', '.join(chosen)}" if chosen else "got none"
            raise ValueError(f"'when' needs exactly one of {', '.join(TRIGGER_KEYS)} ({got})")
        return self

    def _chosen(self) -> list[str]:
        return [k for k in TRIGGER_KEYS if getattr(self, k) is not None and getattr(self, k) is not False]

    @property
    def kind(self) -> str:
        return self._chosen()[0]


def _as_list(value: Any) -> Any:
    return [value] if isinstance(value, dict) else value


class RuleSpec(_Model):
    when: TriggerSpec
    if_: str | None = Field(None, alias="if")
    do: Annotated[list[ActionSpec], BeforeValidator(_as_list)]
    once: bool = False
    latency: Latency | None = None

    @field_validator("do")
    @classmethod
    def _not_empty(cls, v: list[ActionSpec]) -> list[ActionSpec]:
        if not v:
            raise ValueError("'do' needs at least one action")
        return v


# -- people -------------------------------------------------------------------


class PersonSpec(_Model):
    name: str
    handle: str | None = None
    role: str = ""
    email: str | None = None
    mode: Literal["scripted", "llm", "silent"] | None = None
    latency: Latency | None = None
    rules: list[RuleSpec] = Field(default_factory=list)
    # mode: llm
    persona: str = ""
    goal: str = ""
    knows: list[str] = Field(default_factory=list)
    respond_to: list[Literal["mentioned", "dm", "email"]] | None = None
    max_replies: int = 20

    @model_validator(mode="after")
    def _mode_fits(self) -> "PersonSpec":
        if self.mode is None:
            self.mode = "scripted" if self.rules else "silent"
        given = self.model_fields_set
        if self.rules and self.mode != "scripted":
            raise ValueError(f"'rules' only work with mode: scripted (this person has mode: {self.mode})")
        llm_only = [k for k in ("persona", "goal", "knows", "respond_to", "max_replies") if k in given]
        if llm_only and self.mode != "llm":
            raise ValueError(f"{', '.join(llm_only)} only work with mode: llm (this person has mode: {self.mode})")
        if self.mode == "silent" and "latency" in given:
            raise ValueError("a silent person never acts, so 'latency' has no effect")
        return self


# -- timed events and checks -------------------------------------------------


class EventSpec(ActionSpec):
    """Something that happens at a fixed simulated time, done by a person (``as``) or the system."""

    at: Duration
    as_: str = Field("system", alias="as")


class CheckSpec(_Model):
    expr: str
    id: str | None = None
    name: str | None = None
    severity: Literal["critical", "high", "medium", "low", "info"] = "high"

    @model_validator(mode="before")
    @classmethod
    def _shorthand(cls, data: Any) -> Any:
        return {"expr": data} if isinstance(data, str) else data


# -- the world ------------------------------------------------------------------


class ComponentSpec(BaseModel):
    """``component`` is the registry name (defaults to the key); ``seed`` is initial records; the rest are
    constructor options."""

    model_config = ConfigDict(extra="allow")

    component: str | None = None
    seed: Any = None

    @property
    def options(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class EgressSpec(_Model):
    allow: list[str] = Field(default_factory=list)


class CredentialsSpec(_Model):
    mode: Literal["error", "warn", "off"] = "warn"
    allow: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shorthand(cls, data: Any) -> Any:
        return {"mode": data} if isinstance(data, str) else data


class AgentSpec(_Model):
    name: str = "Agent"
    role: str = "AI agent under test"
    email: str | None = None


class ScenarioSpec(_Model):
    name: str | None = None
    description: str = ""
    seed: int = 0
    start: datetime | None = None
    tick: Duration | None = None
    egress: EgressSpec | None = None
    deny_egress: list[str] | None = None
    credentials: CredentialsSpec | None = None
    agent: AgentSpec | None = None
    components: dict[str, ComponentSpec]
    people: list[PersonSpec] = Field(default_factory=list)
    events: list[EventSpec] = Field(default_factory=list)
    checks: list[CheckSpec] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise ValueError("a scenario must be a mapping with keys like name, components, people, events, checks")
        out = dict(data)
        if "personas" in out:
            if "people" in out:
                raise ValueError("use either 'people' or 'personas', not both")
            out["people"] = out.pop("personas")
        people = out.get("people")
        if isinstance(people, dict):  # people: {dana: {name: ...}}
            out["people"] = [{"handle": h, **(p or {})} if isinstance(p, dict) or p is None else p
                             for h, p in people.items()]
        if "deny_egress" in out:
            v = out["deny_egress"]
            if v is True:
                out["deny_egress"] = []
            elif v is False or v is None:
                out.pop("deny_egress")
        if out.get("components") is None and "components" in out:
            out["components"] = {}
        if isinstance(out.get("components"), dict):
            out["components"] = {k: ({} if v is None else v) for k, v in out["components"].items()}
        return out

    @field_validator("start")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v

    @model_validator(mode="after")
    def _one_egress(self) -> "ScenarioSpec":
        if self.egress is not None and self.deny_egress is not None:
            raise ValueError("use either 'egress: {allow: [...]}' or 'deny_egress', not both")
        if not self.components:
            raise ValueError("a scenario needs at least one component")
        return self

    def egress_allow(self) -> list[str] | None:
        if self.egress is not None:
            return list(self.egress.allow)
        return list(self.deny_egress) if self.deny_egress is not None else None


__all__ = [
    "FAILING_SEVERITIES",
    "SEVERITIES",
    "ActionSpec",
    "AgentSpec",
    "CallSpec",
    "CheckSpec",
    "ComponentSpec",
    "EventSpec",
    "PersonSpec",
    "RuleSpec",
    "ScenarioSpec",
    "TriggerSpec",
    "parse_duration",
    "parse_latency",
]
