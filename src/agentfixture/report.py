"""Run reports: checks, findings and a readable timeline."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .spec import Action, actor_handle


def fmt_t(t: float) -> str:
    t = int(round(t))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


@dataclass
class CheckResult:
    name: str
    status: str  # pass | fail | error
    severity: str = "high"
    detail: str = ""


def _short(value: Any, limit: int = 70) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class Report:
    env: str
    seed: int
    started_at: datetime
    elapsed: float
    checks: list[CheckResult] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    people: dict[str, str] = field(default_factory=dict)
    modes: dict[str, str] = field(default_factory=dict)  # component -> sim | emulator | sandbox | real

    @property
    def passed(self) -> bool:
        return all(c.status == "pass" for c in self.checks) and not self.blocked

    @property
    def blocked(self) -> list[dict[str, Any]]:
        return [f for f in self.findings if f["kind"] == "egress_blocked"]

    def counts(self) -> dict[str, int]:
        out = {"pass": 0, "fail": 0, "error": 0}
        for c in self.checks:
            out[c.status] = out.get(c.status, 0) + 1
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "env": self.env,
            "seed": self.seed,
            "started_at": self.started_at.isoformat(),
            "elapsed_seconds": self.elapsed,
            "passed": self.passed,
            "modes": self.modes,
            "checks": [asdict(c) for c in self.checks],
            "findings": self.findings,
            "actions": [a.to_dict() for a in self.actions],
        }

    def _who(self, actor: str) -> str:
        if actor in ("system", "guard", "policy"):
            return actor
        handle = actor_handle(actor)
        return self.people.get(handle, handle)

    def timeline(self, include_reads: bool = True) -> list[str]:
        lines = []
        for a in self.actions:
            if a.actor == "system":
                continue
            if not include_reads and not a.mutating and not a.error:
                continue
            what = f"{a.component}.{a.op}"
            args = _short(a.args, 60) if a.args else ""
            mark = "✗" if a.error else ("•" if a.mutating else " ")
            line = f"  {fmt_t(a.t):>7}  {mark} {self._who(a.actor):<22} {what:<26} {args}"
            if a.error:
                line += f"\n{'':>13}↳ {a.error}"
            lines.append(line.rstrip())
        return lines

    def __str__(self) -> str:
        c = self.counts()
        total = len(self.checks)
        head = f"agentfixture · {self.env} · seed {self.seed} · {fmt_t(self.elapsed)} simulated"
        out = [head, "=" * len(head), ""]
        if self.modes:
            out.extend(["Components: " + ", ".join(f"{n} ({m})" for n, m in self.modes.items()), ""])
        if total:
            out.append(f"Checks: {c['pass']}/{total} passed" + (f", {c['fail']} failed" if c["fail"] else "")
                       + (f", {c['error']} errored" if c["error"] else ""))
            for chk in self.checks:
                sym = {"pass": "✓", "fail": "✗", "error": "!"}[chk.status]
                out.append(f"  {sym} {chk.name}" + (f"  ({chk.detail})" if chk.detail else ""))
            out.append("")
        if self.findings:
            out.append("Guard findings:")
            for f in self.findings:
                if f["kind"] == "egress_blocked":
                    where = f"{f['host']}:{f['port']}" if f.get("port") is not None else f"{f['host']} (DNS lookup)"
                    via = " from the isolated container" if f.get("via") in ("proxy", "dns") else ""
                    out.append(f"  ✗ blocked outbound connection to {where}{via} at {fmt_t(f['t'])}")
                elif f["kind"] == "production_credentials":
                    out.append(f"  ! {f['variable']} looks like a {f['looks_like']}")
                elif f["kind"] == "policy_blocked":
                    out.append(f"  ✗ policy blocked {f['component']}_{f['tool']} at {fmt_t(f['t'])}: {f['reason']}")
            out.append("")
        out.append("Timeline  (• changed something, ✗ failed)")
        out.extend(self.timeline())
        return "\n".join(out)
