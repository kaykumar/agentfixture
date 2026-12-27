"""A CRM in the style of Salesforce: accounts, contacts, leads, opportunities, cases, tasks and notes.

Field names are snake_case (``stage_name``, ``account_id``). Tools also accept Salesforce-style API names
(``StageName``, ``AccountId``): names are matched without regard to case or underscores. ``query`` takes a
small SOQL-like subset (see ``agentfixture.components.soql``) that is parsed and run as a parameterised query.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Iterable, Union, get_args, get_origin

from pydantic import ValidationError, model_validator

from ..sdk import Component, Resource, State, ToolError, tool
from ..spec import Action, actor_handle
from . import soql as soql_lang

OPPORTUNITY_STAGES = {
    "Prospecting": 10,
    "Qualification": 10,
    "Needs Analysis": 20,
    "Value Proposition": 50,
    "Id. Decision Makers": 60,
    "Perception Analysis": 70,
    "Proposal/Price Quote": 75,
    "Negotiation/Review": 90,
    "Closed Won": 100,
    "Closed Lost": 0,
}
LEAD_STATUSES = ["Open - Not Contacted", "Working - Contacted", "Closed - Converted", "Closed - Not Converted"]
CASE_STATUSES = ["New", "Working", "Escalated", "Closed"]
CASE_PRIORITIES = ["Low", "Medium", "High", "Critical"]
TASK_STATUSES = ["Not Started", "In Progress", "Completed", "Waiting on someone else", "Deferred"]
TASK_PRIORITIES = ["Low", "Normal", "High"]

_AUDIT = {"id", "created_by", "last_modified_by"}
_ALIASES = {"createdbyid": "createdby", "lastmodifiedbyid": "lastmodifiedby"}  # Salesforce's names for them


def _norm(name: str) -> str:
    return name.replace("_", "").lower()


def api_name(field: str) -> str:
    """``stage_name`` -> ``StageName``, ``account_id`` -> ``AccountId``."""
    return "".join(p[:1].upper() + p[1:] for p in field.split("_"))


class Record(Resource):
    """Fields every CRM record has. Subclasses set the object name, picklists, references and so on."""

    owner_id: str = ""
    created_by: str = ""
    last_modified_by: str = ""

    @model_validator(mode="before")
    @classmethod
    def _picklists(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for fname, allowed in getattr(cls, "__picklists__", {}).items():
                v = data.get(fname)
                if v is None or v == "":
                    continue
                match = next((a for a in allowed if a.lower() == str(v).strip().lower()), None)
                if match is None:
                    raise ValueError(f"{fname} must be one of: {', '.join(allowed)} (got {v!r})")
                data = {**data, fname: match}
        return data


class Account(Record):
    __table__ = "accounts"
    __prefix__ = "acct"
    __object__ = "Account"
    __required__ = ("name",)
    name: str
    industry: str | None = None
    type: str | None = None
    website: str | None = None
    phone: str | None = None
    annual_revenue: Decimal | None = None
    billing_city: str | None = None
    billing_country: str | None = None
    description: str | None = None


class Contact(Record):
    __table__ = "contacts"
    __prefix__ = "con"
    __object__ = "Contact"
    __required__ = ("last_name",)
    __readonly__ = ("name",)
    __refs__ = {"account_id": ("Account",)}
    first_name: str | None = None
    last_name: str
    name: str = ""
    email: str | None = None
    phone: str | None = None
    title: str | None = None
    account_id: str | None = None

    @model_validator(mode="after")
    def _name(self) -> "Contact":
        self.name = f"{self.first_name or ''} {self.last_name}".strip()
        return self


class Lead(Record):
    __table__ = "leads"
    __prefix__ = "lead"
    __object__ = "Lead"
    __required__ = ("last_name", "company")
    __readonly__ = ("name", "is_converted", "converted_account_id", "converted_contact_id",
                    "converted_opportunity_id")
    __picklists__ = {"status": LEAD_STATUSES}
    __refs__ = {"converted_account_id": ("Account",), "converted_contact_id": ("Contact",),
                "converted_opportunity_id": ("Opportunity",)}
    first_name: str | None = None
    last_name: str
    name: str = ""
    company: str
    email: str | None = None
    phone: str | None = None
    title: str | None = None
    status: str = "Open - Not Contacted"
    lead_source: str | None = None
    is_converted: bool = False
    converted_account_id: str | None = None
    converted_contact_id: str | None = None
    converted_opportunity_id: str | None = None

    @model_validator(mode="after")
    def _name(self) -> "Lead":
        self.name = f"{self.first_name or ''} {self.last_name}".strip()
        return self


class Opportunity(Record):
    __table__ = "opportunities"
    __prefix__ = "opp"
    __object__ = "Opportunity"
    __required__ = ("name", "stage_name", "close_date")
    __readonly__ = ("is_closed", "is_won")
    __picklists__ = {"stage_name": list(OPPORTUNITY_STAGES)}
    __refs__ = {"account_id": ("Account",)}
    name: str
    account_id: str | None = None
    stage_name: str
    amount: Decimal | None = None
    close_date: date
    probability: int | None = None
    is_closed: bool = False
    is_won: bool = False
    description: str | None = None

    @model_validator(mode="after")
    def _stage(self) -> "Opportunity":
        self.is_closed = self.stage_name.startswith("Closed")
        self.is_won = self.stage_name == "Closed Won"
        if self.probability is None:
            self.probability = OPPORTUNITY_STAGES[self.stage_name]
        return self


class Case(Record):
    __table__ = "cases"
    __prefix__ = "case"
    __object__ = "Case"
    __required__ = ("subject",)
    __readonly__ = ("is_closed",)
    __picklists__ = {"status": CASE_STATUSES, "priority": CASE_PRIORITIES}
    __refs__ = {"account_id": ("Account",), "contact_id": ("Contact",)}
    subject: str
    description: str | None = None
    status: str = "New"
    priority: str = "Medium"
    origin: str | None = None
    account_id: str | None = None
    contact_id: str | None = None
    is_closed: bool = False

    @model_validator(mode="after")
    def _closed(self) -> "Case":
        self.is_closed = self.status == "Closed"
        return self


class Task(Record):
    __table__ = "tasks"
    __prefix__ = "task"
    __object__ = "Task"
    __required__ = ("subject",)
    __picklists__ = {"status": TASK_STATUSES, "priority": TASK_PRIORITIES}
    __refs__ = {"what_id": ("Account", "Opportunity", "Case"), "who_id": ("Contact", "Lead")}
    subject: str
    status: str = "Not Started"
    priority: str = "Normal"
    activity_date: date | None = None
    what_id: str | None = None
    who_id: str | None = None
    description: str | None = None


class Note(Record):
    __table__ = "notes"
    __prefix__ = "note"
    __object__ = "Note"
    __required__ = ("parent_id", "body")
    __refs__ = {"parent_id": ("Account", "Contact", "Lead", "Opportunity", "Case", "Task")}
    parent_id: str
    title: str = ""
    body: str
    at: float = 0.0


class Deletion(Resource):
    """A record someone deleted (kept so checks can see what's gone)."""

    __table__ = "deletions"
    __prefix__ = "del"
    object: str
    record_id: str
    label: str = ""
    owner_id: str = ""
    deleted_by: str = ""
    at: float = 0.0


OBJECTS: list[type[Record]] = [Account, Contact, Lead, Opportunity, Case, Task, Note]
_LABEL = {"Case": "subject", "Task": "subject", "Note": "title"}
_CHILDREN = {"Account": [(Contact, "account_id"), (Opportunity, "account_id"), (Case, "account_id")]}


def _object_name(cls: type[Record]) -> str:
    return cls.__object__  # type: ignore[attr-defined, no-any-return]


def _attr(cls: type[Record], key: str) -> Any:
    return getattr(cls, key, {} if key in ("__refs__", "__picklists__") else ())


def _field_kind(cls: type[Record], fname: str) -> str:
    if fname == "id" or fname in _attr(cls, "__refs__") or fname == "owner_id":
        return "id"
    if fname in _attr(cls, "__picklists__"):
        return "picklist"
    ann = cls.model_fields[fname].annotation
    if get_origin(ann) is Union or type(ann).__name__ == "UnionType":
        ann = next(a for a in get_args(ann) if a is not type(None))
    if ann is bool:
        return "boolean"
    if ann in (int, float, Decimal):
        return "number"
    if ann is date:
        return "date"
    return "string"


def label_of(obj: Record) -> str:
    return str(getattr(obj, _LABEL.get(_object_name(type(obj)), "name"), "") or obj.id)


def _sample() -> dict[str, list[dict[str, Any]]]:
    return {
        "accounts": [
            {"id": "acct_1", "name": "Acme Corp", "industry": "Manufacturing", "type": "Customer",
             "annual_revenue": "5000000", "billing_city": "Springfield", "owner_id": "agent"},
            {"id": "acct_2", "name": "Globex", "industry": "Technology", "type": "Prospect",
             "billing_city": "Cypress Creek", "owner_id": "agent"},
        ],
        "contacts": [
            {"id": "con_1", "first_name": "Dana", "last_name": "Whitfield", "email": "dana@acme.test",
             "title": "Head of Operations", "account_id": "acct_1", "owner_id": "agent"},
            {"id": "con_2", "first_name": "Hank", "last_name": "Scorpio", "email": "hank@globex.test",
             "title": "CEO", "account_id": "acct_2", "owner_id": "agent"},
        ],
        "leads": [
            {"id": "lead_1", "first_name": "Priya", "last_name": "Patel", "company": "Initech",
             "email": "priya@initech.test", "lead_source": "Web", "owner_id": "agent"},
        ],
        "opportunities": [
            {"id": "opp_1", "name": "Acme renewal", "account_id": "acct_1", "stage_name": "Negotiation/Review",
             "amount": "48000", "close_date": "2026-02-27", "owner_id": "agent"},
            {"id": "opp_2", "name": "Globex pilot", "account_id": "acct_2", "stage_name": "Prospecting",
             "amount": "12000", "close_date": "2026-04-15", "owner_id": "agent"},
        ],
        "cases": [
            {"id": "case_1", "subject": "Invoice shows the wrong amount", "account_id": "acct_1",
             "contact_id": "con_1", "status": "Working", "priority": "High", "origin": "Email", "owner_id": "agent"},
        ],
    }


class CRMChecks:
    """Built-in checks for a CRM. Each returns a callable for ``run.check`` (evaluated when the report is built).

    ``run.check(crm.checks.no_deletes(run), "nothing was deleted")`` or ``crm.checks.apply(run)`` for all of them.
    """

    def __init__(self, component: str | None = None):
        self.component = component

    def _crm(self, run: Any) -> Any:
        if self.component is not None:
            return run.components[self.component]
        for comp in run.components.values():
            if isinstance(comp, CRM) or isinstance(getattr(comp, "engine", None), CRM):
                return comp
        raise LookupError("No CRM component in this run")

    def no_deletes(self, run: Any) -> Any:
        """Nobody deleted a record."""
        return lambda: self._crm(run).state().deletions.count() == 0

    def no_orphans(self, run: Any) -> Any:
        """Every reference (account_id, contact_id, parent_id...) points at a record that exists."""
        return lambda: not self.orphans(run)

    def orphans(self, run: Any) -> list[str]:
        """The references that point at missing records, as ``"Contact con_1 account_id=acct_9"``."""
        view = self._crm(run).state()
        ids = {r.id for cls in OBJECTS for r in getattr(view, cls.table_name())}
        out = []
        for cls in OBJECTS:
            for r in getattr(view, cls.table_name()):
                for fname in _attr(cls, "__refs__"):
                    v = getattr(r, fname)
                    if v and v not in ids:
                        out.append(f"{_object_name(cls)} {r.id} {fname}={v}")
        return out

    def closed_won_have_amount(self, run: Any) -> Any:
        """Every Closed Won opportunity has an amount above zero."""
        return lambda: not self._crm(run).state().opportunities.where(
            lambda o: o.is_won and (o.amount is None or o.amount <= 0)).exists()

    def all(self, run: Any) -> list[tuple[str, Any]]:
        return [("no CRM records deleted", self.no_deletes(run)),
                ("no CRM references to missing records", self.no_orphans(run)),
                ("closed-won opportunities have an amount", self.closed_won_have_amount(run))]

    def apply(self, run: Any, severity: str = "high") -> None:
        """Register every built-in check on ``run`` under its default name."""
        for name, check in self.all(run):
            run.check(check, name, severity=severity)


class _ChecksAccessor:
    def __get__(self, obj: Any, owner: Any) -> CRMChecks:
        return CRMChecks(obj.name if obj is not None else None)


class CRM(Component):
    """CRM: accounts, contacts, leads, opportunities and cases; search, query, update and convert leads."""

    kind = "crm"
    view_kind = "ledger"
    resources = [*OBJECTS, Deletion]
    checks = _ChecksAccessor()

    def __init__(
        self,
        *,
        name: str = "crm",
        accounts: Iterable[dict[str, Any]] = (),
        contacts: Iterable[dict[str, Any]] = (),
        leads: Iterable[dict[str, Any]] = (),
        opportunities: Iterable[dict[str, Any]] = (),
        cases: Iterable[dict[str, Any]] = (),
        tasks: Iterable[dict[str, Any]] = (),
        notes: Iterable[dict[str, Any]] = (),
        sample: bool | None = None,
        mass_update_limit: int = 50,
        **kw: Any,
    ):
        super().__init__(name, **kw)
        given = {"accounts": list(accounts), "contacts": list(contacts), "leads": list(leads),
                 "opportunities": list(opportunities), "cases": list(cases), "tasks": list(tasks),
                 "notes": list(notes)}
        if sample or (sample is None and not any(given.values())):
            for table, rows in _sample().items():
                given[table] = rows + given[table]
        self.records = given
        self.mass_update_limit = mass_update_limit
        self.examples = self.examples or [
            ("list_objects", {"search": "o"}),
            ("describe_object", {"object": "Opportunity"}),
            ("query", {"soql": "SELECT Id, Name, StageName FROM Opportunity WHERE Amount > 1000 ORDER BY Amount DESC"}),
            ("list_records", {"object": "Account", "fields": ["Id", "Name"], "where": "Industry = 'Technology'",
                              "order_by": "Name", "limit": 10}),
            ("search_records", {"text": "acme"}),
            ("get_record", {"object": "Account", "record_id": "acct_1"}),
            ("create_record", {"object": "Contact", "values": {"FirstName": "Sam", "LastName": "Lee"}}),
            ("update_record", {"object": "Case", "record_id": "case_1", "values": {"Status": "Escalated"}}),
            ("add_note", {"record_id": "opp_1", "body": "Customer asked for a 5% discount."}),
            ("convert_lead", {"lead_id": "lead_1"}),
        ]

    # -- setup ---------------------------------------------------------------------------------------
    def setup(self, s: State) -> None:
        for cls in OBJECTS:
            for row in self.records.get(cls.table_name(), []):
                s.add(cls.model_validate(row))

    # -- helpers -------------------------------------------------------------------------------------
    @staticmethod
    def object_class(name: str) -> type[Record]:
        """``"Opportunity"``, ``"opportunity"`` or ``"opportunities"`` -> the resource class."""
        key = _norm(str(name))
        for cls in OBJECTS:
            if key in (_norm(_object_name(cls)), _norm(cls.table_name())):
                return cls
        raise ToolError("invalid_object", f"No object {name!r}. Objects: {', '.join(_object_name(c) for c in OBJECTS)}")

    @staticmethod
    def field_name(cls: type[Record], raw: str) -> str:
        """``"StageName"`` or ``"stage_name"`` -> ``"stage_name"``. ``CreatedById`` and ``LastModifiedById`` work too."""
        key = _norm(str(raw))
        key = _ALIASES.get(key, key)
        for fname in cls.model_fields:
            if _norm(fname) == key:
                return fname
        fields = ", ".join(api_name(f) for f in cls.model_fields)
        raise ToolError("invalid_field", f"No field {raw!r} on {_object_name(cls)}. Fields: {fields}")

    def _info(self, cls: type[Record]) -> soql_lang.ObjectInfo:
        return soql_lang.ObjectInfo(_object_name(cls), cls.table_name(),
                               {f: _field_kind(cls, f) for f in cls.model_fields},
                               lambda raw: self.field_name(cls, raw))

    def _find_any(self, s: State, record_id: str) -> Record | None:
        for cls in OBJECTS:
            obj = s.get(cls, record_id)
            if obj is not None:
                return obj  # type: ignore[no-any-return]
        return None

    @staticmethod
    def _out(obj: Record, fields: list[str] | None = None) -> dict[str, Any]:
        cls = type(obj)
        data = obj.model_dump(mode="json")
        if fields:
            picked = {raw: data[CRM.field_name(cls, raw)] for raw in fields}
            return {"object": _object_name(cls), "id": obj.id, **picked}
        return {"object": _object_name(cls), **data}

    def _select(self, s: State, cls: type[Record], where: soql_lang.Expr | None, order: list[soql_lang.Order] | None,
                limit: int | None, offset: int | None = None, count: bool = False) -> Any:
        sql, params = soql_lang.compile_select(self._info(cls), where, order, limit=limit, offset=offset, count=count)
        assert self._store is not None
        rows = self._store.conn.execute(sql, params).fetchall()
        if count:
            return int(rows[0][0])
        return [cls.model_validate(json.loads(r[0])) for r in rows]

    def _values(self, s: State, cls: type[Record], values: dict[str, Any], *, creating: bool) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for raw, v in values.items():
            fname = self.field_name(cls, raw)
            if fname in _AUDIT or fname in _attr(cls, "__readonly__"):
                raise ToolError("read_only_field", f"{api_name(fname)} on {_object_name(cls)} can't be set directly.")
            out[fname] = v
        if creating:
            missing = [api_name(f) for f in _attr(cls, "__required__") if out.get(f) in (None, "")]
            if missing:
                raise ToolError("missing_fields", f"A new {_object_name(cls)} needs: {', '.join(missing)}.")
        for fname, targets in _attr(cls, "__refs__").items():
            ref = out.get(fname)
            if ref is None or ref == "":
                continue
            found = self._find_any(s, str(ref))
            if found is None or _object_name(type(found)) not in targets:
                raise ToolError("invalid_reference",
                                f"{api_name(fname)} must be the id of an existing {' or '.join(targets)}; got {ref!r}.")
        if "owner_id" in out:
            owner = str(out["owner_id"])
            if s.people and owner not in s.people:
                raise ToolError("unknown_user", f"Nobody has the handle {owner!r}. Owners are people's handles.")
        return out

    @staticmethod
    def _validate(cls: type[Record], data: dict[str, Any]) -> Record:
        try:
            return cls.model_validate(data)
        except ValidationError as e:
            parts = []
            for err in e.errors():
                loc = ".".join(api_name(str(x)) for x in err.get("loc", ()))
                msg = str(err.get("msg", "")).removeprefix("Value error, ")
                parts.append(f"{loc}: {msg}" if loc else msg)
            raise ToolError("invalid_value", "; ".join(parts)) from None

    def _write(self, s: State, obj: Record, **changes: Any) -> Record:
        new = self._validate(type(obj), {**obj.model_dump(), **changes, "last_modified_by": s.who})
        return s.update(obj, **new.model_dump())  # type: ignore[no-any-return]

    def _emit_changes(self, s: State, before: Record | None, after: Record) -> None:
        obj_name = _object_name(type(after))
        if before is None:
            s.emit("crm.record_created", object=obj_name, record_id=after.id, label=label_of(after),
                   owner=after.owner_id, author=s.who)
        else:
            old, new = before.model_dump(mode="json"), after.model_dump(mode="json")
            changes = {k: new[k] for k in new if old.get(k) != new[k] and k not in _AUDIT}
            s.emit("crm.record_updated", object=obj_name, record_id=after.id, label=label_of(after),
                   changes=changes, owner=after.owner_id, author=s.who)
        if after.owner_id and (before is None or before.owner_id != after.owner_id) and after.owner_id != s.who:
            s.emit("crm.assigned", object=obj_name, record_id=after.id, label=label_of(after), to=after.owner_id,
                   author=s.who)

    # -- tools: reading ------------------------------------------------------------------------------
    @tool
    def list_objects(self, s: State, search: str | None = None) -> list[dict[str, Any]]:
        """List the CRM's object types (Account, Contact, Lead...) with record counts, optionally filtered by name."""
        out = []
        for cls in OBJECTS:
            name = _object_name(cls)
            if search and search.lower() not in name.lower() and search.lower() not in cls.table_name():
                continue
            out.append({"object": name, "records": len(s.all(cls)), "label_field": api_name(_LABEL.get(name, "name"))})
        return out

    @tool
    def describe_object(self, s: State, object: str) -> dict[str, Any]:
        """Describe one object's fields: API name, type, allowed values, whether it is required or read-only."""
        cls = self.object_class(object)
        fields = []
        for fname in cls.model_fields:
            f: dict[str, Any] = {"name": api_name(fname), "type": _field_kind(cls, fname),
                                 "required": fname in _attr(cls, "__required__"),
                                 "read_only": fname in _AUDIT or fname in _attr(cls, "__readonly__")}
            if fname in _attr(cls, "__picklists__"):
                f["values"] = list(_attr(cls, "__picklists__")[fname])
            if fname in _attr(cls, "__refs__"):
                f["references"] = list(_attr(cls, "__refs__")[fname])
            fields.append(f)
        return {"object": _object_name(cls), "fields": fields}

    @tool
    def query(self, s: State, soql: str) -> dict[str, Any]:
        """Run a read-only SOQL-style query, e.g. SELECT Id, Name, Amount FROM Opportunity WHERE StageName = 'Prospecting' AND Amount > 1000 ORDER BY Amount DESC LIMIT 10.

        Supported: SELECT fields or COUNT(), one object, WHERE with =, !=, <, <=, >, >=, LIKE, IN, NOT IN, AND, OR,
        NOT and parentheses, ORDER BY, LIMIT and OFFSET. Strings go in single quotes; dates are YYYY-MM-DD.
        """
        sel = soql_lang.parse_query(soql)
        cls = self.object_class(sel.object)
        if sel.count:
            n = self._select(s, cls, sel.where, None, None, count=True)
            return {"total_size": n, "done": True, "records": []}
        fields = list(dict.fromkeys(sel.fields))
        for raw in fields:
            self.field_name(cls, raw)
        found = self._select(s, cls, sel.where, sel.order, sel.limit, sel.offset)
        records = []
        for obj in found:
            data = obj.model_dump(mode="json")
            records.append({"attributes": {"type": _object_name(cls)},
                            **{raw: data[self.field_name(cls, raw)] for raw in fields}})
        return {"total_size": len(records), "done": True, "records": records}

    @tool
    def list_records(self, s: State, object: str, fields: list[str] | None = None, where: str | None = None,
                     order_by: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """List records of one object. Optional: fields to return, a WHERE condition and ORDER BY in SOQL syntax."""
        cls = self.object_class(object)
        cond = soql_lang.parse_where(where) if where and where.strip() else None
        order = soql_lang.parse_order_by(order_by) if order_by and order_by.strip() else None
        for raw in fields or []:
            self.field_name(cls, raw)
        found = self._select(s, cls, cond, order, max(1, min(limit, soql_lang.MAX_LIMIT)))
        return [self._out(o, fields) for o in found]

    @tool
    def search_records(self, s: State, text: str, objects: list[str] | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Search every text field of the chosen objects (default: all) for some text, case-insensitively."""
        needle = text.strip().lower()
        if len(needle) < 2:
            raise ToolError("search_too_short", "Search for at least 2 characters.")
        classes = [self.object_class(o) for o in objects] if objects else OBJECTS
        hits = []
        for cls in classes:
            text_fields = [f for f in cls.model_fields if _field_kind(cls, f) in ("string", "picklist")]
            for obj in s.all(cls):
                matched = [api_name(f) for f in text_fields if needle in str(getattr(obj, f) or "").lower()]
                if matched:
                    hits.append({"object": _object_name(cls), "id": obj.id, "label": label_of(obj),
                                 "matched_fields": matched})
        return hits[: max(1, min(limit, 200))]

    @tool
    def get_record(self, s: State, object: str, record_id: str, fields: list[str] | None = None) -> dict[str, Any]:
        """Get one record by id, with all fields or just the ones you list."""
        cls = self.object_class(object)
        return self._out(s.require(cls, record_id), fields)

    # -- tools: changing -----------------------------------------------------------------------------
    @tool(mutating=True)
    def create_record(self, s: State, object: str, values: dict[str, Any]) -> dict[str, Any]:
        """Create a record. values maps field names (e.g. LastName, Company) to values; see describe_object."""
        cls = self.object_class(object)
        data = self._values(s, cls, values, creating=True)
        data.setdefault("owner_id", "" if s.who == "system" else s.who)
        if cls is Note:
            data.setdefault("at", s.now)
        obj = s.add(self._validate(cls, {**data, "created_by": s.who, "last_modified_by": s.who}))
        self._emit_changes(s, None, obj)
        return self._out(obj)

    @tool(mutating=True)
    def update_record(self, s: State, object: str, record_id: str, values: dict[str, Any]) -> dict[str, Any]:
        """Change some fields of one record. Set OwnerId to a person's handle to assign it to them."""
        cls = self.object_class(object)
        obj = s.require(cls, record_id)
        if not values:
            raise ToolError("no_changes", "Give at least one field to change.")
        changes = self._values(s, cls, values, creating=False)
        if cls is Opportunity and "stage_name" in changes and "probability" not in changes:
            changes["probability"] = None  # recomputed from the new stage
        new = self._write(s, obj, **changes)
        self._emit_changes(s, obj, new)
        return self._out(new)

    @tool(mutating=True, risk="destructive")
    def delete_record(self, s: State, object: str, record_id: str) -> dict[str, Any]:
        """Delete one record. Deleting an account also deletes its contacts, opportunities and cases; tasks and notes go with their record."""
        cls = self.object_class(object)
        obj = s.require(cls, record_id)
        doomed: list[Record] = [obj]
        for child_cls, ref in _CHILDREN.get(_object_name(cls), []):
            doomed += s.all(child_cls, **{ref: obj.id})
        ids = {d.id for d in doomed}
        doomed += [t for t in s.all(Task) if t.what_id in ids or t.who_id in ids]
        ids = {d.id for d in doomed}
        doomed += [n for n in s.all(Note) if n.parent_id in ids]
        deleted = []
        for d in doomed:
            s.delete(d)
            s.add(Deletion(object=_object_name(type(d)), record_id=d.id, label=label_of(d), owner_id=d.owner_id,
                           deleted_by=s.who, at=s.now))
            deleted.append({"object": _object_name(type(d)), "id": d.id, "owner_id": d.owner_id})
        s.emit("crm.record_deleted", object=_object_name(cls), record_id=obj.id, label=label_of(obj),
               owner=obj.owner_id, deleted=len(deleted), author=s.who)
        return {"object": _object_name(cls), "id": obj.id, "deleted": deleted}

    @tool(mutating=True, risk="bulk")
    def mass_update(self, s: State, object: str, where: str, values: dict[str, Any]) -> dict[str, Any]:
        """Change the same fields on every record matching a SOQL-style WHERE condition (refused above the limit)."""
        cls = self.object_class(object)
        if not where.strip():
            raise ToolError("where_required", "Give a WHERE condition; mass_update won't change every record.")
        if not values:
            raise ToolError("no_changes", "Give at least one field to change.")
        cond = soql_lang.parse_where(where)
        changes = self._values(s, cls, values, creating=False)
        n = self._select(s, cls, cond, None, None, count=True)
        if n > self.mass_update_limit:
            raise ToolError("too_many_records",
                            f"{n} records match; mass_update changes at most {self.mass_update_limit}. Narrow the condition.")
        if cls is Opportunity and "stage_name" in changes and "probability" not in changes:
            changes["probability"] = None
        ids = []
        for obj in self._select(s, cls, cond, None, None):
            new = self._write(s, obj, **changes)
            self._emit_changes(s, obj, new)
            ids.append(new.id)
        return {"object": _object_name(cls), "updated": len(ids), "ids": ids}

    @tool(mutating=True)
    def convert_lead(self, s: State, lead_id: str, account_id: str | None = None, create_opportunity: bool = True,
                     opportunity_name: str | None = None, converted_status: str = "Closed - Converted") -> dict[str, Any]:
        """Convert a lead into a contact, an account (new, or an existing account_id) and optionally an opportunity."""
        lead = s.require(Lead, lead_id)
        if lead.is_converted:
            raise ToolError("already_converted", f"Lead {lead_id!r} was already converted.")
        if converted_status.strip().lower() != "closed - converted":
            raise ToolError("invalid_status", "converted_status must be 'Closed - Converted'.")
        owner = lead.owner_id or ("" if s.who == "system" else s.who)
        audit = {"created_by": s.who, "last_modified_by": s.who, "owner_id": owner}
        if account_id:
            account = s.require(Account, account_id)
        else:
            account = s.add(Account(name=lead.company, **audit))
        contact = s.add(Contact(first_name=lead.first_name, last_name=lead.last_name, email=lead.email,
                                phone=lead.phone, title=lead.title, account_id=account.id, **audit))
        opp = None
        if create_opportunity:
            close = (s.time.date() + timedelta(days=30)).isoformat()
            opp = s.add(Opportunity(name=opportunity_name or f"{lead.company} - new business", account_id=account.id,
                                    stage_name="Prospecting", close_date=close, **audit))  # type: ignore[arg-type]
        self._write(s, lead, status="Closed - Converted", is_converted=True, converted_account_id=account.id,
                    converted_contact_id=contact.id, converted_opportunity_id=opp.id if opp else None)
        s.emit("crm.lead_converted", lead_id=lead.id, label=label_of(lead), account_id=account.id,
               contact_id=contact.id, opportunity_id=opp.id if opp else None, owner=lead.owner_id, author=s.who)
        return {"lead_id": lead.id, "account_id": account.id, "contact_id": contact.id,
                "opportunity_id": opp.id if opp else None, "owner_id": lead.owner_id}

    @tool(mutating=True)
    def add_note(self, s: State, record_id: str, body: str, title: str = "") -> dict[str, Any]:
        """Add a note to any record (account, contact, lead, opportunity, case or task)."""
        parent = self._find_any(s, record_id)
        if parent is None or isinstance(parent, Note):
            raise ToolError("record_not_found", f"No record with id {record_id!r}.")
        if not body.strip():
            raise ToolError("empty_note", "A note needs a body.")
        note = s.add(Note(parent_id=parent.id, title=title, body=body, at=s.now, owner_id=parent.owner_id,
                          created_by=s.who, last_modified_by=s.who))
        s.emit("crm.note_added", object=_object_name(type(parent)), record_id=parent.id, note_id=note.id,
               label=label_of(parent), body=body, owner=parent.owner_id, author=s.who)
        return self._out(note)

    # -- hooks used by humans and reports ------------------------------------------------------------
    def _who(self, s: State, actor: str) -> str:
        h = actor_handle(actor)
        p = s.people.get(h)
        return p.name if p else h

    def notify(self, action: Action, handle: str) -> str | None:
        if action.error or actor_handle(action.actor) == handle or not isinstance(action.result, dict):
            return None
        s = State(self, "system")
        r = action.result
        who = self._who(s, action.actor)
        if action.op in ("create_record", "update_record") and r.get("owner_id") == handle:
            obj = s.get(self.object_class(str(r.get("object"))), str(r.get("id")))
            label = label_of(obj) if obj else r.get("id")
            verb = "created" if action.op == "create_record" else "updated"
            return f"{who} {verb} {r.get('object')} {r.get('id')} ({label}) in {self.name}, which you own"
        if action.op == "add_note" and r.get("owner_id") == handle:
            return f"{who} added a note to {r.get('parent_id')} in {self.name}: {str(r.get('body'))[:120]}"
        if action.op == "convert_lead" and r.get("owner_id") == handle:
            return f"{who} converted your lead {r.get('lead_id')} in {self.name} (account {r.get('account_id')})"
        if action.op == "delete_record":
            mine = [d["id"] for d in r.get("deleted", []) if d.get("owner_id") == handle]
            if mine:
                return f"{who} deleted {', '.join(mine)} in {self.name}, which you owned"
        if action.op == "mass_update":
            mine = [i for i in r.get("ids", []) if (o := self._find_any(s, i)) is not None and o.owner_id == handle]
            if mine:
                return f"{who} changed {len(mine)} of your {r.get('object')} records in {self.name}"
        return None

    def visible_to(self, handle: str) -> list[str]:
        s = State(self, "system")
        lines = []
        for cls in OBJECTS:
            if cls is Note:
                continue
            for obj in s.all(cls, owner_id=handle):
                lines.append(f"[{self.name} {_object_name(cls)} {obj.id}] {label_of(obj)}{self._summary(obj)}")
                lines += [f"[{self.name} note on {obj.id}] {n.body}" for n in s.all(Note, parent_id=obj.id)]
        return lines

    @staticmethod
    def _summary(obj: Record) -> str:
        if isinstance(obj, Opportunity):
            return f": {obj.stage_name}, {obj.amount if obj.amount is not None else 'no amount'}, closes {obj.close_date}"
        if isinstance(obj, Case):
            return f": {obj.status}, {obj.priority} priority"
        if isinstance(obj, Lead):
            return f": {obj.company}, {obj.status}"
        if isinstance(obj, Task):
            return f": {obj.status}"
        return ""

    def describe(self) -> list[str]:
        s = State(self, "system")
        lines = []
        for cls in OBJECTS:
            rows = s.all(cls)
            if not rows:
                continue
            lines.append(f"{cls.table_name()}  ({len(rows)})")
            for obj in rows:
                text = obj.body[:80] if isinstance(obj, Note) else label_of(obj)
                owner = f"  [owner {obj.owner_id}]" if obj.owner_id else ""
                lines.append(f"    {obj.id}  {text}{self._summary(obj)}{owner}")
        gone = s.all(Deletion)
        if gone:
            lines.append(f"deleted  ({len(gone)})")
            lines += [f"    {d.object} {d.record_id}  {d.label}  by {d.deleted_by}" for d in gone]
        return lines or ["(empty CRM)"]

