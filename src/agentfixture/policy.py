"""Policies: rules checked before every agent tool call (the "guarded" in guarded real mode).

    from agentfixture.policy import Policy

    policy = (Policy()
        .read_only("crm")                                         # block every mutating CRM tool
        .require_approval(risk="money", over=100, approver=ask)   # someone approves refunds over 100
        .rate_limit("chat_post_message", per_minute=5)
        .deny("bank_*"))

    env = Env.builder("support").with_(...).policy(policy).build()

The run calls ``policy.check(...)`` for every tool call the agent makes, before the tool runs, in
every mode (``sim``, ``sandbox`` and ``real``). Calls made by simulated people are not checked. A
blocked call raises ``ToolError("blocked_by_policy", ...)``, so the agent sees an error result; it is
written to the action log with actor ``"policy"`` and added to the run's findings.

Rules use each tool's metadata: ``mutating`` and ``risk`` (``"money"``, ``"data"``, ``"destructive"``...).
Tool patterns are globs matched against the name the agent sees (``"bank_*"``, ``"chat_post_message"``);
``"chat.post_message"`` works too.

**Amounts** (for ``over=``): the first of these arguments that holds a number is used, scaled to
major units (dollars, euros): ``amount``, ``amount_usd``, ``total`` (as is) and ``amount_cents``,
``amount_in_cents``, ``amount_minor`` (divided by 100). Pass ``amount_args={"amount": 0.01}`` for an
API whose ``amount`` is in cents (Stripe's is). If a rule has ``over=`` and no amount can be found,
approval is required: the policy can't tell the call is small.

**Approvers** (``approver=``):

* a callable ``fn(request) -> bool | str``: ``True`` approves; ``False`` or a string (the reason) blocks.
  ``request`` is an ``ApprovalRequest`` with the tool, arguments, amount and the live run.
* a simulated person's handle, e.g. ``"priya"``: their behaviour must have an ``approve(request)``
  method returning the same; otherwise the call is blocked with an explanation.
* ``"console"``: ask on the terminal (``/dev/tty``, so it works even under ``agentfixture mcp``,
  whose stdin is the MCP connection). With no terminal, the call is blocked.
* ``None`` or ``"deny"`` (the default): the call is blocked. Useful as "never without a person".

**Rate limits** count the agent's calls that passed the policy, in a sliding window. ``clock="auto"``
(default) uses simulated time for ``sim`` components and wall-clock time for ``sandbox`` and ``real``
ones (a simulated minute passes after about 30 tool calls, which means nothing to a real API);
``clock="sim"`` or ``clock="wall"`` force one.
"""

from __future__ import annotations

import fnmatch
import importlib
import time
import weakref
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

from .sdk.component import ToolError
from .spec import ToolSpec

AMOUNT_ARGS: dict[str, float] = {
    "amount": 1,
    "amount_usd": 1,
    "total": 1,
    "amount_cents": 0.01,
    "amount_in_cents": 0.01,
    "amount_minor": 0.01,
}

Approver = Any  # Callable[[ApprovalRequest], bool | str] | str | None


@dataclass
class ApprovalRequest:
    """What an approver is asked to decide."""

    component: str
    tool: str  # the component's tool name, e.g. "create_refund"
    name: str  # what the agent called, e.g. "payments_create_refund"
    args: dict[str, Any]
    amount: Decimal | None
    risk: str | None
    mode: str
    reason: str
    run: Any = field(repr=False, default=None)

    def summary(self) -> str:
        amt = f" for {self.amount}" if self.amount is not None else ""
        return f"{self.name}{amt} ({self.mode}): {self.reason}"


def _matches(patterns: Iterable[str], component: str, tool: str) -> bool:
    names = (f"{component}_{tool}", f"{component}.{tool}")
    return any(fnmatch.fnmatchcase(n, p) for p in patterns for n in names)


def amount_of(args: Mapping[str, Any], amount_args: Mapping[str, float] | None = None) -> Decimal | None:
    """The amount of money a call moves, in major units, or None if no amount argument is present."""
    for key, scale in (amount_args or AMOUNT_ARGS).items():
        if key not in args or args[key] is None or isinstance(args[key], bool):
            continue
        try:
            return Decimal(str(args[key])) * Decimal(str(scale))
        except (InvalidOperation, ValueError):
            continue
    return None


@dataclass
class _Rule:
    kind: str  # deny | read_only | approval | rate
    label: str
    patterns: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    risk: str | None = None
    mutating: bool | None = None
    over: Decimal | None = None
    approver: Approver = None
    amount_args: dict[str, float] | None = None
    limit: int = 0
    window: float = 60.0
    clock: str = "auto"

    def selects(self, component: str, tool: str, spec: ToolSpec) -> bool:
        if self.patterns and not _matches(self.patterns, component, tool):
            return False
        if self.components and component not in self.components:
            return False
        if self.risk is not None and spec.risk != self.risk:
            return False
        if self.mutating is not None and spec.mutating != self.mutating:
            return False
        return True


class _RunState:
    def __init__(self) -> None:
        self.specs: dict[tuple[str, str], ToolSpec] = {}
        self.windows: dict[int, list[float]] = {}


class Policy:
    """Rules for what the agent may do. Methods return the policy, so calls chain."""

    def __init__(self) -> None:
        self.rules: list[_Rule] = []
        self._state: "weakref.WeakKeyDictionary[Any, _RunState]" = weakref.WeakKeyDictionary()

    # -- building -------------------------------------------------------------
    def deny(self, *tools: str) -> "Policy":
        """Block these tools outright (glob patterns on the name the agent sees, e.g. ``"bank_*"``)."""
        if not tools:
            raise ValueError("deny() needs at least one tool pattern")
        self.rules.append(_Rule("deny", f"deny {', '.join(tools)}", patterns=list(tools)))
        return self

    def read_only(self, *components: str) -> "Policy":
        """Block every mutating tool of these components; reads still work."""
        if not components:
            raise ValueError("read_only() needs at least one component name")
        self.rules.append(_Rule("read_only", f"read_only {', '.join(components)}", components=list(components)))
        return self

    def require_approval(
        self,
        risk: str | None = None,
        over: float | int | str | Decimal | None = None,
        approver: Approver = None,
        *,
        tools: Iterable[str] = (),
        components: Iterable[str] = (),
        amount_args: Mapping[str, float] | None = None,
    ) -> "Policy":
        """Calls that match need an approver's yes before they run.

        A call matches when its tool has this ``risk`` (if given), is one of ``tools`` or in ``components``
        (if given), and moves more than ``over`` (if given). With no ``risk``, ``tools`` or ``components``,
        every mutating tool matches.
        """
        tools, components = list(tools), list(components)
        mutating = True if risk is None and not tools and not components else None
        parts = [f"risk={risk}" if risk else "", f"over {over}" if over is not None else "",
                 ", ".join(tools + components)]
        self.rules.append(_Rule(
            "approval", "require_approval " + (" ".join(p for p in parts if p) or "for mutating tools"),
            patterns=tools, components=components, risk=risk, mutating=mutating,
            over=Decimal(str(over)) if over is not None else None, approver=approver,
            amount_args=dict(amount_args) if amount_args else None,
        ))
        return self

    def rate_limit(self, *tools: str, per_minute: int | None = None, per_hour: int | None = None,
                   clock: str = "auto") -> "Policy":
        """At most ``per_minute`` (or ``per_hour``) calls to the matching tools, counted together."""
        if not tools:
            raise ValueError("rate_limit() needs at least one tool pattern")
        if (per_minute is None) == (per_hour is None):
            raise ValueError("rate_limit() needs exactly one of per_minute= or per_hour=")
        if clock not in ("auto", "sim", "wall"):
            raise ValueError("clock must be 'auto', 'sim' or 'wall'")
        limit, window, unit = (per_minute, 60.0, "minute") if per_minute is not None else (per_hour, 3600.0, "hour")
        if int(limit) < 1:  # type: ignore[arg-type]
            raise ValueError("rate limits must allow at least one call")
        self.rules.append(_Rule("rate", f"rate_limit {', '.join(tools)} {limit}/{unit}", patterns=list(tools),
                                limit=int(limit), window=window, clock=clock))  # type: ignore[arg-type]
        return self

    # -- checking -------------------------------------------------------------
    def _run_state(self, run: Any) -> _RunState:
        st = self._state.get(run)
        if st is None:
            st = self._state[run] = _RunState()
        return st

    def _spec(self, run: Any, st: _RunState, component: str, tool: str) -> ToolSpec:
        key = (component, tool)
        if key not in st.specs:
            for spec in run.components[component].tools():
                st.specs[(component, spec.name)] = spec
        return st.specs.get(key) or ToolSpec(tool, "", {}, mutating=True)

    def check(self, run: Any, component: str, tool: str, args: Mapping[str, Any] | None = None) -> None:
        """Raise ``ToolError("blocked_by_policy")`` if the agent may not make this call now."""
        args = dict(args or {})
        st = self._run_state(run)
        spec = self._spec(run, st, component, tool)
        mode = getattr(run.components[component], "mode", "sim")
        name = f"{component}_{tool}"

        for rule in self.rules:
            if rule.kind == "deny" and rule.selects(component, tool, spec):
                self._block(run, component, tool, args, rule, f"{name} is not allowed")
            if rule.kind == "read_only" and component in rule.components and spec.mutating:
                self._block(run, component, tool, args, rule, f"{component} is read-only; {name} changes data")

        now_by_rule: dict[int, float] = {}
        for i, rule in enumerate(self.rules):
            if rule.kind != "rate" or not rule.selects(component, tool, spec):
                continue
            use_wall = rule.clock == "wall" or (rule.clock == "auto" and mode in ("sandbox", "real"))
            now = time.monotonic() if use_wall else float(run.now)
            stamps = [t for t in st.windows.get(i, []) if now - rule.window < t <= now]  # drops stamps after a reset
            st.windows[i] = stamps
            if len(stamps) >= rule.limit:
                self._block(run, component, tool, args, rule, f"rate limit reached for {name} ({rule.label})")
            now_by_rule[i] = now

        for rule in self.rules:
            if rule.kind != "approval" or not rule.selects(component, tool, spec):
                continue
            amount = amount_of(args, rule.amount_args)
            if rule.over is not None and amount is not None and amount <= rule.over:
                continue
            why = (f"amount {amount} is over {rule.over}" if amount is not None and rule.over is not None
                   else "no amount found to compare with the limit" if rule.over is not None
                   else f"{name} needs approval")
            req = ApprovalRequest(component, tool, name, args, amount, spec.risk, mode, why, run)
            ok, who, detail = self._ask(rule.approver, req)
            if ok:
                run.record("policy", "approved", {"tool": name, "approver": who, "amount": _num(amount), "rule": rule.label},
                           actor="policy")
                continue
            self._block(run, component, tool, args, rule, f"{why}; approval {detail}", approver=who)

        for i, now in now_by_rule.items():
            st.windows.setdefault(i, []).append(now)

    def _ask(self, approver: Approver, req: ApprovalRequest) -> tuple[bool, str, str]:
        """Returns (approved, who, detail)."""
        if approver is None or approver == "deny":
            return False, "nobody", "is required and no approver is configured"
        if approver == "console":
            answer = ask_terminal(f"agentfixture policy: approve {req.summary()}? [y/N] ")
            if answer is None:
                return False, "console", "could not be asked: no terminal"
            return answer.strip().lower() in ("y", "yes"), "console", "was declined at the console"
        if isinstance(approver, str):
            human = (getattr(req.run, "humans", None) or {}).get(approver)
            fn = getattr(getattr(human, "behaviour", None), "approve", None)
            if not callable(fn):
                return False, approver, (f"could not be asked: {approver!r} is not a simulated person with an "
                                         "approve(request) method")
            return self._verdict(fn(req), approver)
        if callable(approver):
            return self._verdict(approver(req), getattr(approver, "__name__", "approver"))
        raise TypeError(f"approver must be a callable, a person's handle, 'console' or None, not {approver!r}")

    @staticmethod
    def _verdict(answer: Any, who: str) -> tuple[bool, str, str]:
        if answer is True:
            return True, who, "granted"
        if isinstance(answer, str) and answer:
            return False, who, f"was declined by {who}: {answer}"
        return False, who, f"was declined by {who}"

    def _block(self, run: Any, component: str, tool: str, args: dict[str, Any], rule: _Rule, reason: str,
               **extra: Any) -> None:
        run.record(component, tool, args, error=f"blocked_by_policy: {reason}", actor="policy")
        run.findings.append({"kind": "policy_blocked", "component": component, "tool": tool, "rule": rule.label,
                             "reason": reason, "t": run.now, **extra})
        raise ToolError("blocked_by_policy", reason, rule=rule.label)

    # -- config ---------------------------------------------------------------
    @classmethod
    def from_config(cls, data: Mapping[str, Any] | None) -> "Policy":
        """Build a policy from the ``policy:`` section of ``agentfixture.yaml`` (see docs/PROFILES.md)."""
        p = cls()
        if not data:
            return p
        if not isinstance(data, Mapping):
            raise ValueError(f"policy must be a mapping, not {type(data).__name__}")
        unknown = set(data) - {"deny", "read_only", "require_approval", "rate_limit"}
        if unknown:
            raise ValueError(f"policy: unknown key(s) {sorted(unknown)}; use deny, read_only, require_approval, rate_limit")
        if data.get("deny"):
            p.deny(*_strings(data["deny"]))
        if data.get("read_only"):
            p.read_only(*_strings(data["read_only"]))
        for item in _items(data.get("require_approval")):
            extra = set(item) - {"risk", "over", "approver", "tools", "components", "amount_args"}
            if extra:
                raise ValueError(f"policy.require_approval: unknown key(s) {sorted(extra)}")
            p.require_approval(item.get("risk"), item.get("over"), resolve_approver(item.get("approver")),
                               tools=_strings(item.get("tools", [])), components=_strings(item.get("components", [])),
                               amount_args=item.get("amount_args"))
        for item in _items(data.get("rate_limit")):
            extra = set(item) - {"tool", "tools", "per_minute", "per_hour", "clock"}
            if extra:
                raise ValueError(f"policy.rate_limit: unknown key(s) {sorted(extra)}")
            tools = _strings(item.get("tools", item.get("tool", [])))
            p.rate_limit(*tools, per_minute=item.get("per_minute"), per_hour=item.get("per_hour"),
                         clock=item.get("clock", "auto"))
        return p

    def describe(self) -> list[str]:
        return [r.label for r in self.rules]

    def __repr__(self) -> str:
        return f"<Policy {self.describe()}>"


def resolve_approver(value: Any) -> Approver:
    """Config value -> approver: ``console``, ``deny``, a person's handle, or ``module:function``."""
    if isinstance(value, str) and ":" in value and not value.startswith("human:"):
        module, attr = value.split(":", 1)
        return getattr(importlib.import_module(module), attr)
    if isinstance(value, str) and value.startswith("human:"):
        return value.split(":", 1)[1]
    return value


def ask_terminal(prompt: str) -> str | None:
    """Ask a yes/no question on the controlling terminal; None if there isn't one."""
    try:
        with open("/dev/tty", "r+") as tty:
            tty.write(prompt)
            tty.flush()
            return tty.readline()
    except OSError:
        return None


def _num(amount: Decimal | None) -> str | None:
    return str(amount) if amount is not None else None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value or []]


def _items(value: Any) -> list[Mapping[str, Any]]:
    if not value:
        return []
    items = [value] if isinstance(value, Mapping) else list(value)
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError(f"policy rules must be mappings, not {item!r}")
    return items


__all__ = ["AMOUNT_ARGS", "ApprovalRequest", "Policy", "amount_of", "ask_terminal", "resolve_approver"]
