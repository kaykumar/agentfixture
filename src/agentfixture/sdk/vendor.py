"""Vendor shapes for flavours: the vendor's ids, result shapes and error bodies.

A flavour copies a vendor's tool names, descriptions and argument names. A ``VendorShape`` makes what comes
back look like the vendor too::

    from agentfixture.sdk import IdKind, ResultMap, VendorErrors, VendorShape, flavour, slack_style_id

    shape = VendorShape(
        ids={"channel": IdKind(slack_style_id("C"), fields=("channel_id",), vendor_pattern=r"C0[A-Z0-9]{9}")},
        results={"list_channels": ResultMap(key="channels", rename={"channel": "id"})},
        envelope=lambda result, cx: {"ok": True, **result},
        errors=VendorErrors(lambda code, message, err: {"ok": False, "error": code},
                            codes={"not_a_member": "not_in_channel"}),
    )
    slack = flavour(Chat(["general"]), "slack", tools=..., map=..., shape=shape)

Ids are deterministic: the same run seed gives the same vendor ids, and an id stays the same for the whole
run, across snapshots and resets. Every vendor id the flavour hands out is accepted back in arguments and
turned into the engine's id. Anything that isn't a known vendor id (an engine id, a channel name, a handle) is
passed to the engine unchanged, so old calls keep working.

The engine's state, typed queries, people's hooks and the action log keep the engine's view: records and
ids as the engine stores them, results and error codes as the engine returned them. Only the agent sees the
vendor's shapes.
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Mapping, Union

from ..spec import actor_handle
from .component import State, ToolError

if TYPE_CHECKING:  # pragma: no cover
    from .flavour import Flavour

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
UPPER36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_SF_CHECKSUM = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"


# -- ids --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class IdRequest:
    """What an id maker gets: the kind, the engine id, a retry counter and the call's context."""

    kind: str
    engine_id: str
    attempt: int
    context: "ShapeContext"
    hint: Mapping[str, Any] = field(default_factory=dict)

    def digest(self) -> bytes:
        """32 bytes that depend only on the run seed, the component, the kind, the engine id and the attempt."""
        cx = self.context
        raw = f"{cx.seed}\0{cx.flavour.name}\0{self.kind}\0{self.engine_id}\0{self.attempt}"
        return hashlib.sha256(raw.encode()).digest()

    def token(self, length: int, alphabet: str = BASE62) -> str:
        """A deterministic string of ``length`` characters from ``alphabet``."""
        n = int.from_bytes(self.digest(), "big")
        out = []
        for _ in range(length):
            n, i = divmod(n, len(alphabet))
            out.append(alphabet[i])
        return "".join(out)

    def number(self) -> int | None:
        """The trailing number of the engine id (``msg_7`` -> 7), or None."""
        m = re.search(r"(\d+)$", self.engine_id)
        return int(m.group(1)) if m else None


IdMaker = Callable[[IdRequest], str]


@dataclass(frozen=True)
class IdKind:
    """One kind of vendor id (a channel, a user, a record...).

    * ``make``: turns an engine id into a vendor id. Use a ready-made one (``slack_style_id("C")``,
      ``guid()``, ``salesforce_id("001")``, ``prefixed("cus_")``) or your own function of an ``IdRequest``.
      When two engine ids would get the same vendor id, it is called again with ``attempt`` + 1.
    * ``fields``: argument names and result keys whose values are ids of this kind (at any depth).
    * ``pattern``: a regex for the engine's ids of this kind. Strings in results that match it in full are
      mapped wherever they are (``msg_\\d+``), before ``fields`` are looked at.
    * ``vendor_pattern``: a regex for vendor ids of this kind. Known vendor ids that match it are mapped back
      inside the text of the shape's ``scan`` arguments (a SOQL query, a message).
    * ``normalize``: the canonical form of an incoming vendor id, before it is looked up (Salesforce turns a
      15-character id or a miscased 18-character one into the 18-character id).
    """

    make: IdMaker
    fields: tuple[str, ...] = ()
    pattern: str | None = None
    vendor_pattern: str | None = None
    normalize: Callable[[str], str] | None = None


def prefixed(prefix: str, length: int = 14, alphabet: str = BASE62) -> IdMaker:
    """Ids like ``cus_N3kq0Tq1aZ9bXy``: a prefix and ``length`` deterministic characters."""
    return lambda req: prefix + req.token(length, alphabet)


def slack_style_id(prefix: str) -> IdMaker:
    """Slack-style ids: ``C`` (channel), ``U`` (user), ``D`` (direct message), then ``0`` and 9 of ``A-Z0-9``."""
    return lambda req: f"{prefix}0{req.token(9, UPPER36)}"


def guid() -> IdMaker:
    """Microsoft-style GUIDs (``8c2a6a3e-...``), deterministic per run seed."""
    return lambda req: str(uuid.UUID(bytes=req.digest()[:16], version=4))


def salesforce_checksum(id15: str) -> str:
    """The 3-character suffix that makes a 15-character Salesforce id case-safe."""
    if len(id15) != 15:
        raise ValueError(f"A 15-character id is needed, got {id15!r}")
    out = ""
    for chunk in (id15[0:5], id15[5:10], id15[10:15]):
        bits = sum(1 << i for i, ch in enumerate(chunk) if "A" <= ch <= "Z")
        out += _SF_CHECKSUM[bits]
    return out


def salesforce_id18(id15: str) -> str:
    """A 15-character Salesforce id plus its checksum."""
    return id15 + salesforce_checksum(id15)


def salesforce_normalize(value: str) -> str:
    """The canonical 18-character id for a 15-character id or an 18-character id in any case.

    Anything that isn't a well-formed id comes back unchanged.
    """
    if len(value) == 15 and value.isalnum():
        return salesforce_id18(value)
    if len(value) == 18 and value.isalnum():
        suffix = value[15:].upper()
        if any(c not in _SF_CHECKSUM for c in suffix):
            return value
        chars = list(value[:15])
        for chunk, c in enumerate(suffix):
            bits = _SF_CHECKSUM.index(c)
            for i in range(5):
                pos = chunk * 5 + i
                chars[pos] = chars[pos].upper() if bits >> i & 1 else chars[pos].lower()
        fixed = "".join(chars)
        return fixed + suffix if salesforce_checksum(fixed) == suffix else value
    return value


def is_salesforce_id(value: str) -> bool:
    """True for an 18-character id whose checksum is right, or any 15-character alphanumeric id."""
    if len(value) == 15:
        return value.isalnum()
    return len(value) == 18 and value.isalnum() and salesforce_checksum(value[:15]) == value[15:]


def salesforce_id(key_prefix: Union[str, Callable[[IdRequest], str]], pod: str = "5g") -> IdMaker:
    """18-character Salesforce-style ids: a 3-character key prefix (``001`` Account), a pod, zeros, 5
    deterministic characters and the case-safe checksum. ``key_prefix`` may be a function of the request."""

    def make(req: IdRequest) -> str:
        prefix = key_prefix(req) if callable(key_prefix) else key_prefix
        body = f"{prefix[:3]:0>3}{pod[:2]:0>2}00000{req.token(5)}"
        return salesforce_id18(body)

    return make


SALESFORCE_ID_PATTERN = r"\b[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?\b"


class VendorIds:
    """The run's two-way map between engine ids and vendor ids. Flavours make one per run."""

    def __init__(self, kinds: Mapping[str, IdKind]):
        self.kinds = dict(kinds)
        self._fwd: dict[tuple[str, str], str] = {}
        self._rev: dict[str, tuple[str, str]] = {}
        self._patterns = {k: re.compile(v.pattern) for k, v in self.kinds.items() if v.pattern}
        self._by_field: dict[str, list[str]] = {}
        for name, kind in self.kinds.items():
            for f in kind.fields:
                self._by_field.setdefault(f, []).append(name)
        scans = [f"(?:{v.vendor_pattern})" for v in self.kinds.values() if v.vendor_pattern]
        self._scan = re.compile("|".join(scans)) if scans else None

    def _kind(self, kind: str) -> IdKind:
        try:
            return self.kinds[kind]
        except KeyError:
            raise KeyError(f"No id kind {kind!r}. Kinds: {', '.join(self.kinds) or 'none'}") from None

    def to_vendor(self, kind: str, engine_id: str, cx: "ShapeContext", **hint: Any) -> str:
        key = (kind, str(engine_id))
        found = self._fwd.get(key)
        if found is not None:
            return found
        maker = self._kind(kind).make
        for attempt in range(1000):
            vid = maker(IdRequest(kind, str(engine_id), attempt, cx, hint))
            owner = self._rev.get(vid)
            if owner is None or owner == key:
                self._fwd[key] = vid
                self._rev[vid] = key
                return vid
        raise RuntimeError(f"Couldn't make a unique {kind} id for {engine_id!r}")  # pragma: no cover

    def lookup(self, vendor_id: str, kind: str | None = None) -> tuple[str, str] | None:
        """``(kind, engine_id)`` for a vendor id handed out in this run, or None."""
        candidates = [vendor_id]
        kinds = [kind] if kind else list(self.kinds)
        for k in kinds:
            norm = self.kinds[k].normalize if k in self.kinds else None
            if norm is not None:
                candidates.append(norm(vendor_id))
        for c in candidates:
            hit = self._rev.get(c)
            if hit is not None and (kind is None or hit[0] == kind):
                return hit
        return None

    def to_engine(self, kind: str | None, vendor_id: str) -> str:
        """The engine id behind a vendor id, or the value unchanged when it isn't one this run handed out."""
        hit = self.lookup(vendor_id, kind)
        return hit[1] if hit else vendor_id

    def pairs(self, kind: str | None = None) -> dict[str, str]:
        """Engine id -> vendor id for everything handed out so far (of one kind, or all)."""
        return {e: v for (k, e), v in self._fwd.items() if kind is None or k == kind}

    # -- walking arguments and results --------------------------------------------------------------------
    def inbound(self, obj: Any, scan: tuple[str, ...], key: str | None = None) -> Any:
        """Vendor ids in arguments -> engine ids."""
        if isinstance(obj, dict):
            return {k: self.inbound(v, scan, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.inbound(v, scan, key) for v in obj]
        if not isinstance(obj, str):
            return obj
        for kind in self._by_field.get(key or "", []):
            hit = self.lookup(obj, kind)
            if hit:
                return hit[1]
        hit = self.lookup(obj)
        if hit:
            return hit[1]
        if key in scan and self._scan is not None:
            return self._scan.sub(lambda m: self.to_engine(None, m.group(0)), obj)
        return obj

    def outbound(self, obj: Any, cx: "ShapeContext", key: str | None = None) -> Any:
        """Engine ids in results -> vendor ids, by ``pattern`` first, then by result key (``fields``)."""
        if isinstance(obj, dict):
            return {k: self.outbound(v, cx, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.outbound(v, cx, key) for v in obj]
        if not isinstance(obj, str) or not obj:
            return obj
        for kind, pat in self._patterns.items():
            if pat.fullmatch(obj):
                return self.to_vendor(kind, obj, cx)
        kinds = self._by_field.get(key or "")
        if kinds:
            return self.to_vendor(kinds[0], obj, cx)
        return obj

    def unmask(self, text: str) -> str:
        """Replace quoted engine ids in an error message with the vendor ids the agent knows."""
        for (_, eid), vid in self._fwd.items():
            text = text.replace(f"'{eid}'", f"'{vid}'")
        return text


# -- the context result functions get ----------------------------------------------------------------------


class ShapeContext:
    """What a result function, an envelope or an id maker gets about the call being shaped."""

    def __init__(self, flavour: "Flavour", tool: str = "", args: Mapping[str, Any] | None = None,
                 actor: str = "agent"):
        self.flavour = flavour
        self.tool = tool
        self.args = dict(args or {})
        self.actor = actor
        self._state: State | None = None

    @property
    def ids(self) -> VendorIds:
        return self.flavour.vendor_ids

    @property
    def engine_tool(self) -> str:
        """The engine tool behind the vendor tool (the tool's own name for tools added with ``@flavour.tool``)."""
        route = self.flavour._routes.get(self.tool)
        return route.map.engine if route else self.tool

    @property
    def run(self) -> Any:
        return self.flavour._ctx

    @property
    def seed(self) -> Any:
        return getattr(self.run, "seed", 0)

    @property
    def who(self) -> str:
        """The caller's handle (``agent``, or a person's handle)."""
        return actor_handle(self.actor)

    @property
    def state(self) -> State:
        """The engine's records, read as ``system``."""
        if self._state is None:
            self._state = State(self.flavour.engine, "system")
        return self._state

    @property
    def people(self) -> dict[str, Any]:
        return getattr(self.run, "people", None) or {}

    def vendor_id(self, kind: str, engine_id: Any, **hint: Any) -> Any:
        """The vendor id for an engine id (``None`` and ``""`` come back as they are)."""
        if engine_id is None or engine_id == "":
            return engine_id
        return self.ids.to_vendor(kind, str(engine_id), self, **hint)

    def engine_id(self, kind: str | None, vendor_id: str) -> str:
        return self.ids.to_engine(kind, vendor_id)

    def map_ids(self, obj: Any) -> Any:
        """Map engine ids in ``obj`` to vendor ids by the kinds' ``fields`` and ``pattern``."""
        return self.ids.outbound(obj, self)

    def time(self, at: float) -> datetime:
        """The simulated time ``at`` seconds into the run."""
        if self.run is not None:
            t: datetime = self.run.clock.at(at)
            return t
        return datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc) + timedelta(seconds=at)

    def iso(self, at: float) -> str:
        """``2026-01-05T09:00:12Z``."""
        t = self.time(at).astimezone(timezone.utc)
        return t.strftime("%Y-%m-%dT%H:%M:%S") + (f".{t.microsecond // 1000:03d}Z" if t.microsecond else "Z")


ResultFn = Callable[[Any, ShapeContext], Any]


@dataclass(frozen=True)
class ResultMap:
    """A declarative result shape: rename the keys of each record, map ids, add constants, and wrap.

    ``rename`` maps engine keys to vendor keys (``None`` drops the key; keys not listed stay). Ids are then
    mapped by the vendor's keys (the id kinds' ``fields``) and the kinds' ``pattern``. ``add`` adds constant
    keys to each record. ``key`` wraps the result: ``{key: result, **extra}``. A list result is shaped
    record by record.
    """

    key: str | None = None
    rename: Mapping[str, Union[str, None]] = field(default_factory=dict)
    add: Mapping[str, Any] = field(default_factory=dict)
    extra: Mapping[str, Any] = field(default_factory=dict)

    def _record(self, r: Any, cx: ShapeContext) -> Any:
        if not isinstance(r, dict):
            return cx.map_ids(r)
        out: dict[str, Any] = {}
        for k, v in r.items():
            new = self.rename.get(k, k)
            if new is not None:
                out[new] = v
        return {**cx.map_ids(out), **self.add}

    def __call__(self, result: Any, cx: ShapeContext) -> Any:
        r = [self._record(x, cx) for x in result] if isinstance(result, list) else self._record(result, cx)
        if self.key is None:
            return r
        return {self.key: r, **self.extra}


ErrorBody = Callable[[str, str, ToolError], Any]


@dataclass(frozen=True)
class VendorErrors:
    """How engine errors look to the agent.

    ``body(code, message, error)`` builds the vendor's error body from the vendor code, the message and the
    engine's ``ToolError``. ``codes`` maps engine error codes (``fnmatch`` patterns such as ``*_not_found``
    work) to a vendor code or to ``(vendor code, message)``. ``default`` is the code for engine errors
    ``codes`` doesn't list: a string, a function of the engine code, or None to keep the engine's code.
    """

    body: ErrorBody
    codes: Mapping[str, Union[str, tuple[str, str]]] = field(default_factory=dict)
    default: Union[str, Callable[[str], str], None] = None

    def vendor_code(self, engine_code: str) -> tuple[str, str | None]:
        found = self.codes.get(engine_code)
        if found is None:
            found = next((v for k, v in self.codes.items() if fnmatch.fnmatchcase(engine_code, k)), None)
        if found is None:
            if self.default is None:
                return engine_code, None
            return (self.default(engine_code) if callable(self.default) else self.default), None
        if isinstance(found, tuple):
            return found[0], found[1]
        return found, None


@dataclass(frozen=True)
class VendorShape:
    """The vendor's ids, result shapes and errors for a flavour (``flavour(..., shape=VendorShape(...))``).

    * ``ids``: id kinds by name (see ``IdKind``).
    * ``results``: vendor tool name -> a ``ResultMap`` or a function ``(engine_result, cx) -> vendor_result``.
      A function maps ids itself (``cx.vendor_id(kind, engine_id)``, ``cx.map_ids(obj)``). Tools not listed
      get their ids mapped by the kinds' ``fields`` and ``pattern``.
    * ``envelope``: ``(result, cx) -> result``, applied to every successful result (Slack's ``{"ok": true}``).
    * ``errors``: a ``VendorErrors``.
    * ``scan``: vendor argument names whose text may contain vendor ids (a SOQL query, a message).
    """

    ids: Mapping[str, IdKind] = field(default_factory=dict)
    results: Mapping[str, Union[ResultMap, ResultFn]] = field(default_factory=dict)
    envelope: Callable[[Any, ShapeContext], Any] | None = None
    errors: VendorErrors | None = None
    scan: tuple[str, ...] = ()

    def shape_result(self, result: Any, cx: ShapeContext) -> Any:
        fn = self.results.get(cx.tool)
        out = fn(result, cx) if fn is not None else cx.map_ids(result)
        return self.envelope(out, cx) if self.envelope is not None else out

    def shape_error(self, err: ToolError, cx: ShapeContext) -> ToolError:
        if err.body is not None:  # already shaped (a flavour over a flavour, or a tool that raised one)
            return err
        message = cx.ids.unmask(err.message)
        code, override = self.errors.vendor_code(err.code) if self.errors else (err.code, None)
        message = override or message
        out = ToolError(code, message, **err.details)
        out.engine_code = err.code
        out.body = self.errors.body(code, message, err) if self.errors else None
        return out


def camel(code: str) -> str:
    """``team_not_found`` -> ``teamNotFound``."""
    first, *rest = code.split("_")
    return first + "".join(p[:1].upper() + p[1:] for p in rest)
