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

Records, ids and results are the engine's: ids like ``acct_1`` and snake_case fields. Field names in
``data``, ``fields``, WHERE clauses and queries may be written Salesforce-style (``StageName``, ``AccountId``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from ..components.crm import CRM
from ..sdk.flavour import Flavour, flavour, from_mcp_schema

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


def salesforce_compatible(
    *,
    name: str = "salesforce",
    schema: Any = SCHEMA,
    map: Mapping[str, Any] | None = None,
    hide: Iterable[str] = (),
    **crm_options: Any,
) -> Flavour:
    """Salesforce-compatible CRM tools over the ``CRM`` engine. ``crm_options`` go to ``CRM`` (accounts, leads...).

    With a captured ``schema``, entries of the built-in map whose tool isn't in it are dropped. Add or change
    entries with ``map`` and leave out vendor tools the engine can't support with ``hide``.
    """
    tools = from_mcp_schema(schema, strip_prefix=PREFIX)
    names = {t.name for t in tools}
    mapping = {k: v for k, v in {**MAP, **dict(map or {})}.items() if k in names}
    return flavour(
        CRM(name=name, **crm_options),
        "salesforce",
        name=name,
        tools=tools,
        map=mapping,
        hide=hide,
        summary="Salesforce-compatible CRM (virtual): accounts, contacts, leads, opportunities and cases",
    )
