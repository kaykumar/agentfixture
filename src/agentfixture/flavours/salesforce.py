"""Salesforce-compatible CRM tools on the generic ``CRM`` engine.

The tool schema in ``schemas/salesforce.tools.json`` is illustrative and hand-written in the style of a
Salesforce MCP server. It isn't the official schema of any server, and this flavour isn't affiliated with or
endorsed by Salesforce. To copy a real server, capture its tools and point ``schema`` at the file::

    agentfixture capture --command "<command that starts the server>" -o salesforce.tools.json
    agentfixture parity agentfixture.flavours.salesforce:salesforce_compatible --against salesforce.tools.json --exposed

The vendor's tool names start with ``salesforce_``, so the schema is loaded with ``strip_prefix="salesforce_"``
and the component is called ``salesforce``: the run then exposes ``salesforce_query`` and friends, the vendor's
own names. In ``sandbox`` or ``real`` mode, give the remote section the same ``strip_prefix`` so the tool names
(and the metadata policies use, such as ``delete_record``'s risk) line up with this flavour's.

Results look like Salesforce's REST API: records carry ``attributes`` and API field names (``StageName``,
``OwnerId``), ids are 18-character ids with the right key prefix (``001`` Account, ``003`` Contact, ``00Q``
Lead, ``006`` Opportunity, ``500`` Case, ``00T`` Task, ``002`` Note, ``005`` User) and a valid case-safe
checksum, queries return ``{"totalSize", "done", "records"}``, writes return ``{"id", "success": true,
"errors": []}`` and errors are ``[{"message": ..., "errorCode": "INVALID_FIELD", "fields": []}]``. The
15-character form of an id, an 18-character id in any case and the engine's own ids (``acct_1``) are all
accepted, also inside queries and WHERE clauses. People's handles work as owner ids. ``vendor_shapes=False``
gives the engine's results, ids (``acct_1``) and errors instead.

Field names in ``data``, ``fields``, WHERE clauses and queries may be written Salesforce-style (``StageName``,
``AccountId``) or snake_case (``stage_name``).
"""

from __future__ import annotations

import dataclasses
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..components.crm import _LABEL, CRM, OBJECTS, Deletion, Record, _attr, _field_kind, _object_name, api_name
from ..sdk.component import ToolError, plural
from ..sdk.flavour import Flavour, flavour, from_mcp_schema
from ..sdk.vendor import (
    SALESFORCE_ID_PATTERN,
    IdKind,
    IdRequest,
    ShapeContext,
    VendorErrors,
    VendorShape,
    salesforce_id,
    salesforce_normalize,
)

SCHEMA = Path(__file__).parent / "schemas" / "salesforce.tools.json"
PREFIX = "salesforce_"

MAP = {
    "search_objects": ("list_objects", {"searchPattern": "search"}),
    "describe_object": ("describe_object", {"objectName": "object"}),
    "query": ("query", {"query": "soql"}),
    "query_records": ("list_records", {"objectName": "object", "whereClause": "where", "orderBy": "order_by"}),
    "search_all": ("search_records", {"searchTerm": "text"}),
    "get_record": ("get_record", {"objectName": "object", "recordId": "record_id"}),
    "create_record": ("create_record", {"objectName": "object", "data": "values"}),
    "update_record": ("update_record", {"objectName": "object", "recordId": "record_id", "data": "values"}),
    "delete_record": ("delete_record", {"objectName": "object", "recordId": "record_id"}),
    "convert_lead": ("convert_lead", {"leadId": "lead_id", "accountId": "account_id",
                                      "createOpportunity": "create_opportunity",
                                      "opportunityName": "opportunity_name", "convertedStatus": "converted_status"}),
}


# -- Salesforce REST-style results -----------------------------------------------------------------------

API_VERSION = "v60.0"
KEY_PREFIX = {"Account": "001", "Contact": "003", "Lead": "00Q", "Opportunity": "006", "Case": "500",
              "Task": "00T", "Note": "002", "User": "005"}
_USER_FIELDS = ("owner_id", "created_by", "last_modified_by")
_SF_FIELD = {"id": "Id", "created_by": "CreatedById", "last_modified_by": "LastModifiedById"}


def sf_field(fname: str) -> str:
    """The engine's ``stage_name`` -> Salesforce's ``StageName`` (``created_by`` -> ``CreatedById``)."""
    return _SF_FIELD.get(fname) or api_name(fname)


def _record_object(req: IdRequest) -> str:
    obj = req.hint.get("object")
    if not obj:
        s = req.context.state
        found = next((c for c in OBJECTS if s.get(c, req.engine_id) is not None), None)
        if found is not None:
            obj = _object_name(found)
        else:
            gone = s.find(Deletion, record_id=req.engine_id)
            obj = gone.object if gone else ""
    return KEY_PREFIX.get(str(obj), "000")


def _rid(cx: ShapeContext, engine_id: Any, obj: str | None = None) -> Any:
    if engine_id is None or engine_id == "":
        return None
    return cx.vendor_id("record", engine_id, **({"object": obj} if obj else {}))


def _attributes(obj: str, vid: Any) -> dict[str, Any]:
    out = {"type": obj}
    if vid:
        out["url"] = f"/services/data/{API_VERSION}/sobjects/{obj}/{vid}"
    return out


def _value(cx: ShapeContext, cls: type[Record], fname: str, v: Any) -> Any:
    if fname == "id":
        return _rid(cx, v, _object_name(cls))
    if fname in _USER_FIELDS:
        return cx.vendor_id("user", v) if v else None
    if fname in _attr(cls, "__refs__"):
        return _rid(cx, v)
    if _field_kind(cls, fname) == "number" and isinstance(v, str):
        d = Decimal(v)
        return int(d) if d == d.to_integral_value() and "." not in v else float(d)
    return v


def _record(cx: ShapeContext, r: dict[str, Any], fields: list[str] | None = None) -> dict[str, Any]:
    """An engine record (``{"object": ..., "id": ..., fields...}``) as a Salesforce record."""
    cls = CRM.object_class(r["object"])
    obj = _object_name(cls)
    vid = _rid(cx, r.get("id"), obj)
    out: dict[str, Any] = {"attributes": _attributes(obj, vid)}
    if fields:
        out["Id"] = vid
        for raw in fields:
            fname = CRM.field_name(cls, raw)
            out[sf_field(fname)] = _value(cx, cls, fname, r.get(raw))
        return out
    for k, v in r.items():
        if k != "object":
            out[sf_field(k)] = _value(cx, cls, k, v)
    return out


def _query(r: dict[str, Any], cx: ShapeContext) -> dict[str, Any]:
    records = []
    for rec in r["records"]:
        cls = CRM.object_class(rec["attributes"]["type"])
        obj = _object_name(cls)
        fields = {CRM.field_name(cls, raw): v for raw, v in rec.items() if raw != "attributes"}
        vid = _rid(cx, fields.get("id"), obj)
        out: dict[str, Any] = {"attributes": _attributes(obj, vid)}
        out.update({sf_field(f): _value(cx, cls, f, v) for f, v in fields.items()})
        records.append(out)
    return {"totalSize": r["total_size"] if not records else len(records), "done": r["done"], "records": records}


def _query_records(r: list[dict[str, Any]], cx: ShapeContext) -> dict[str, Any]:
    fields = cx.args.get("fields") or None
    records = [_record(cx, rec, fields) for rec in r]
    return {"totalSize": len(records), "done": True, "records": records}


def _describe_global(r: list[dict[str, Any]], cx: ShapeContext) -> dict[str, Any]:
    return {"encoding": "UTF-8", "maxBatchSize": 200, "sobjects": [
        {"name": o["object"], "label": o["object"], "labelPlural": plural(o["object"]),
         "keyPrefix": KEY_PREFIX.get(o["object"]), "custom": False, "queryable": True, "searchable": True,
         "createable": True, "updateable": True, "deletable": True}
        for o in r]}


_SF_TYPES = {"number": "double", "id": "reference"}


def _label(name: str) -> str:
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    return re.sub(r" Id$", " ID", words)


def _describe(r: dict[str, Any], cx: ShapeContext) -> dict[str, Any]:
    obj = r["object"]
    cls = CRM.object_class(obj)
    fields = []
    for f, fname in zip(r["fields"], cls.model_fields, strict=True):
        name = sf_field(fname)
        kind = "id" if fname == "id" else "reference" if fname in _USER_FIELDS else _SF_TYPES.get(f["type"], f["type"])
        refs = ["User"] if fname in _USER_FIELDS else list(f.get("references", []))
        fields.append({
            "name": name, "label": "Record ID" if fname == "id" else _label(name), "type": kind,
            "nillable": not f["required"] and fname != "id",
            "createable": not f["read_only"], "updateable": not f["read_only"],
            "picklistValues": [{"value": v, "label": v, "active": True, "defaultValue": False}
                               for v in f.get("values", [])],
            "referenceTo": refs,
        })
    return {"name": obj, "label": obj, "labelPlural": plural(obj), "keyPrefix": KEY_PREFIX.get(obj),
            "custom": False, "createable": True, "updateable": True, "deletable": True, "queryable": True,
            "fields": fields}


def _search(r: list[dict[str, Any]], cx: ShapeContext) -> dict[str, Any]:
    out = []
    for hit in r:
        vid = _rid(cx, hit["id"], hit["object"])
        label_field = api_name(_LABEL.get(hit["object"], "name"))
        out.append({"attributes": _attributes(hit["object"], vid), "Id": vid, label_field: hit["label"]})
    return {"searchRecords": out}


def _saved(r: dict[str, Any], cx: ShapeContext) -> dict[str, Any]:
    return {"id": _rid(cx, r["id"], r["object"]), "success": True, "errors": []}


def _converted(r: dict[str, Any], cx: ShapeContext) -> dict[str, Any]:
    return {"leadId": _rid(cx, r["lead_id"], "Lead"), "accountId": _rid(cx, r["account_id"], "Account"),
            "contactId": _rid(cx, r["contact_id"], "Contact"),
            "opportunityId": _rid(cx, r["opportunity_id"], "Opportunity"), "success": True, "errors": []}


# For tools without a result function (ones you add): the result keys that hold ids, and the engine's ids.
_RECORD_FIELDS = ("recordId", "leadId", "accountId", "id", "record_id", "parent_id", "account_id", "contact_id",
                  "lead_id", "opportunity_id", "what_id", "who_id", "converted_account_id", "converted_contact_id",
                  "converted_opportunity_id", "ids")
_ENGINE_ID = r"(?:acct|con|lead|opp|case|task|note)_\d+"


def _error_body(code: str, message: str, err: ToolError) -> list[dict[str, Any]]:
    return [{"message": message, "errorCode": code, "fields": []}]


SHAPE = VendorShape(
    ids={
        "record": IdKind(salesforce_id(_record_object), fields=_RECORD_FIELDS, pattern=_ENGINE_ID,
                         vendor_pattern=SALESFORCE_ID_PATTERN, normalize=salesforce_normalize),
        "user": IdKind(salesforce_id("005"), fields=_USER_FIELDS + ("deleted_by",),
                       vendor_pattern=SALESFORCE_ID_PATTERN, normalize=salesforce_normalize),
    },
    results={
        "search_objects": _describe_global,
        "describe_object": _describe,
        "query": _query,
        "query_records": _query_records,
        "search_all": _search,
        "get_record": lambda r, cx: _record(cx, r, cx.args.get("fields") or None),
        "create_record": _saved,
        "update_record": _saved,
        "delete_record": _saved,
        "convert_lead": _converted,
    },
    errors=VendorErrors(_error_body, codes={
        "invalid_object": "INVALID_TYPE",
        "invalid_field": "INVALID_FIELD",
        "invalid_query": "MALFORMED_QUERY",
        "invalid_arguments": "INVALID_FIELD",
        "*_not_found": "NOT_FOUND",
        "read_only_field": "INVALID_FIELD_FOR_INSERT_UPDATE",
        "missing_fields": "REQUIRED_FIELD_MISSING",
        "invalid_reference": "INVALID_CROSS_REFERENCE_KEY",
        "unknown_user": "INVALID_CROSS_REFERENCE_KEY",
        "invalid_value": "FIELD_INTEGRITY_EXCEPTION",
        "already_exists": "DUPLICATE_VALUE",
        "already_converted": "CANNOT_UPDATE_CONVERTED_LEAD",
        "unknown_tool": "NOT_FOUND",
    }, default=str.upper),
    scan=("query", "whereClause"),
)


def salesforce_compatible(
    *,
    name: str = "salesforce",
    schema: Any = SCHEMA,
    map: Mapping[str, Any] | None = None,
    hide: Iterable[str] = (),
    vendor_shapes: bool = True,
    **crm_options: Any,
) -> Flavour:
    """Salesforce-compatible CRM tools over the ``CRM`` engine. ``crm_options`` go to ``CRM`` (accounts, leads...).

    With a captured ``schema``, entries of the built-in map whose tool isn't in it are dropped. Add or change
    entries with ``map`` and leave out vendor tools the engine can't support with ``hide``. Tools you add get
    their ids mapped to Salesforce-style ids, but keep the engine's result shape.
    ``vendor_shapes=False`` gives the engine's results, ids and errors instead of Salesforce-style ones.
    """
    tools = from_mcp_schema(schema, strip_prefix=PREFIX)
    names = {t.name for t in tools}
    mapping = {k: v for k, v in {**MAP, **dict(map or {})}.items() if k in names}
    hidden = set(hide)
    shape = None
    if vendor_shapes:
        results = {k: v for k, v in SHAPE.results.items() if k in names and k not in hidden and k not in (map or {})}
        shape = dataclasses.replace(SHAPE, results=results)
    return flavour(
        CRM(name=name, **crm_options),
        "salesforce",
        name=name,
        tools=tools,
        map=mapping,
        hide=hide,
        summary="Salesforce-compatible CRM (virtual): accounts, contacts, leads, opportunities and cases",
        shape=shape,
    )
