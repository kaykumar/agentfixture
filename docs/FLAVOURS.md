# Flavours and tool parity

An **engine** is a component with the domain logic and state: `Chat`, `Email`, `Payments`, a brokerage.
A **flavour** is a thin face over an engine that offers one vendor's tools: their names, their descriptions
(copied word for word) and their input schemas. The state, snapshots, views, typed queries and simulated
people all keep working, because they come from the engine.

Models choose what to do from tool names, descriptions and schemas. If the virtual tools differ from the real
ones, the agent behaves differently in tests than in production. **Parity** checks catch that.

## Make a flavour

```python
from agentfixture.components import Chat
from agentfixture.sdk import ToolMap, flavour, from_mcp_schema

chat = flavour(
    Chat(["general", "ops"]), "slack",
    tools=from_mcp_schema("slack.tools.json", strip_prefix="slack_"),  # captured from the real server
    map={
        "post_message": ToolMap("post_message", args={"channel_id": "channel", "unfurl_links": None}),
        "get_channel_history": ("read_channel", {"channel_id": "channel"}),
        "send_direct_message": ("send_dm", {"user_id": "to"}),
        "get_users": "list_people",
    },
)
```

`flavour(engine, vendor, *, tools=None, map=None, descriptions=None, name=None, hide=None, examples=None, shape=None)`:

| Argument | What it does |
|---|---|
| `engine` | An engine component instance. The flavour works on its own copy. |
| `vendor` | The vendor's name. The component name defaults to it (lowercase, `_` for other characters). |
| `tools` | The vendor's tool specs, usually `from_mcp_schema(...)`. The flavour then offers exactly these tools, with their descriptions and schemas copied verbatim. |
| `map` | Vendor tool name to engine tool (forms below). Vendor tools with the same name as an engine tool need no entry. |
| `descriptions` | Replace some tool descriptions. |
| `hide` | Tool names to leave out: vendor tools the engine can't support, or engine tools the vendor doesn't have. |
| `name` | The component name in the run. The run exposes each tool as `<name>_<tool>`. |
| `examples` | Example calls for `conformance()`. By default, the engine's examples translated to vendor names (examples the vendor's arguments can't express are skipped). |
| `shape` | A `VendorShape`: the vendor's ids, result shapes and error bodies (see [Vendor shapes](#vendor-shapes)). Without it, results, ids and errors are the engine's. |

Without `tools`, the flavour offers the mapped tools, with schemas derived from the engine's and arguments
renamed, plus every engine tool nobody mapped to, under its own name (unless hidden).

### How a vendor tool maps to an engine tool

| Form | Meaning |
|---|---|
| `"read_channel"` | Same argument names. |
| `("read_channel", {"channel_id": "channel"})` | Rename vendor arguments to engine arguments. Arguments you don't list keep their names. |
| `{"unfurl_links": None}` in the rename map | Accept this vendor argument and ignore it. |
| `ToolMap(engine, args=..., defaults=..., description=..., schema=..., mutating=..., risk=...)` | Everything else. `defaults` fills engine arguments the vendor doesn't send. `args` may also be a function `vendor_args -> engine_args`; then give `schema=` or a vendor schema. |

Mistakes are caught when the flavour is built: a vendor tool with no engine tool, a vendor argument the engine
has no place for, a required engine argument the vendor never sends, a typo in `hide`.

### What the agent and the log see

- `run.tools()` lists the vendor tools, and argument errors use the vendor's argument names.
- The action log records the vendor tool name and the arguments the agent sent:
  `run.actions.where(component="slack", op="post_message")`.
- Results are the engine's results, unless the flavour has a `shape`: then the agent gets the vendor's ids,
  result shapes and error bodies, while the engine's state, typed queries and the action log's `result` and
  `error` stay the engine's (see [Vendor shapes](#vendor-shapes)).
- Simulated people (and any actor other than the agent) may also call the engine's own tool names, so built-in
  behaviours such as `reply()` work on flavours. Where a name is both, they get the engine tool.
- `@my_flavour.tool` adds a vendor tool the engine has no equivalent for. Its `State` uses the engine's records.

### Tool names

Names follow model-API rules: letters, digits, `_` and `-` (`^[a-zA-Z0-9_-]+$`), and the exposed name
`<component>_<tool>` must fit in 64 characters. Vendor conventions such as `chat-postMessage` are fine. Names with
dots or slashes must be renamed through `map` (parity will report the difference).

When the vendor's names start with the vendor name (`slack_post_message`), load the schema with
`strip_prefix="slack_"` and call the component `slack`: the run then exposes the vendor's own names. Compare
them with `exposed=True` (`--exposed`).

## Vendor shapes

Tool names and schemas decide what the agent calls. What comes back decides what it does next: an agent built
against Slack looks for `"ok"` and passes `C0...` channel ids around; one built against Salesforce reads
`records[0].Id` and `errorCode`. A `VendorShape` makes the flavour's results, ids and errors look like the
vendor's:

```python
from agentfixture.sdk import IdKind, ResultMap, VendorErrors, VendorShape, flavour, slack_style_id

shape = VendorShape(
    ids={
        "channel": IdKind(slack_style_id("C"), fields=("channel_id",), vendor_pattern=r"\bC0[A-Z0-9]{9}\b"),
        "user": IdKind(slack_style_id("U"), fields=("user_id",)),
    },
    results={
        "list_channels": lambda r, cx: {"channels": [{"id": cx.vendor_id("channel", c["channel"]),
                                                      "name": c["channel"]} for c in r]},
        "get_users": ResultMap(key="members", rename={"handle": "user_id"}),  # ids mapped by the new key
    },
    envelope=lambda r, cx: {"ok": True, **r},
    errors=VendorErrors(lambda code, message, err: {"ok": False, "error": code},
                        codes={"not_a_member": "not_in_channel", "*_not_found": "not_found"}),
    scan=("text",),
)
slack = flavour(Chat(["general"]), "slack", tools=..., map=..., shape=shape)
```

| Part | What it does |
|---|---|
| `ids` | Id kinds by name. An `IdKind(make, fields=(), pattern=None, vendor_pattern=None, normalize=None)` turns engine ids into vendor ids with `make`, and back. `fields` are argument names and result keys that hold ids of this kind. `pattern` is a regex for the engine's ids: strings in results that match it are mapped wherever they are. `vendor_pattern` finds vendor ids inside the text of the `scan` arguments. `normalize` gives an incoming vendor id its canonical form (Salesforce's 15-character ids). |
| `results` | Per vendor tool, a `ResultMap(key=None, rename={}, add={}, extra={})` or a function `(engine_result, cx) -> vendor_result`. `cx` is a `ShapeContext`: `cx.vendor_id(kind, engine_id)`, `cx.map_ids(obj)`, `cx.args` (the vendor arguments), `cx.state` (the engine's records), `cx.people`, `cx.iso(seconds)`. Tools not listed get their ids mapped by `fields` and `pattern`. |
| `envelope` | `(result, cx) -> result`, applied to every successful result. |
| `errors` | `VendorErrors(body, codes={}, default=None)`. `codes` maps engine error codes (`fnmatch` patterns work) to a vendor code, or to `(code, message)`. `default` is the code for the rest: a string, a function of the engine code, or `None` to keep it. `body(code, message, err)` builds what the agent sees. |
| `scan` | Vendor argument names whose text may hold vendor ids (a SOQL query, a message with `<@U0...>`). |

Ready-made id makers: `slack_style_id("C")` (`C0K3J9QW2ZP`), `guid()`, `salesforce_id("001")` (18 characters
with a valid case-safe checksum; the prefix may be a function of the request), `prefixed("cus_", 14)`. Your
own is any function of an `IdRequest` (`req.engine_id`, `req.token(n, alphabet)`, `req.number()`, `req.hint`,
`req.context`).

How ids behave:

- **Deterministic.** A vendor id is derived from the run seed, the component, the kind and the engine id. The
  same seed gives the same ids; another seed gives other ids.
- **Stable for the run.** An id stays the same across snapshots, restores and `run.reset()`.
- **Accepted back.** Every vendor id the run handed out is turned back into the engine's id in arguments: by
  `fields`, wherever it is the whole value, and inside `scan` arguments. Anything else (an engine id, a channel
  name, a handle) reaches the engine unchanged, so old calls keep working.
- **Known to tests.** During a run, `run.components["slack"].vendor_id("channel", "general")` gives the id the
  agent sees (and makes it acceptable as input), and `.engine_id(vendor_id)` goes the other way.

Error messages quote the vendor ids the agent knows instead of the engine's. A `ToolError` from a shaped
flavour has the vendor's `code`, the vendor's `body` (`run.handle()` sends it to the model) and the engine's
`engine_code`.

What stays the engine's: the records (`run["slack"].messages`), typed queries, snapshots, people's
behaviours (they call engine tools and get engine results), and in the action log the `result` and the
`error` code (`op` and `args` are what the agent sent). Checks written against engine state keep working.

Tools added with `@my_flavour.tool` get their ids mapped, the envelope and the error bodies; they return their
own result shape.

## Start a flavour: `agentfixture new flavour`

```bash
agentfixture new flavour hubspot --engine crm --from-mcp hubspot.tools.json
agentfixture new flavour acme_chat --engine chat          # without a schema: the engine's tools, renamed
```

`--engine` is `chat`, `teams`, `slack`, `email`, `payments`, `bank`, `sql`, `crm`, or `module:Class` for your
own engine. It creates `agentfixture-<name>/` with:

- `src/agentfixture_<name>/__init__.py`: `<name>_compatible()`, a `MAP` guessed from the tool and argument
  names (each guess marked `TODO: check the guess`), `HIDE` with the vendor tools it couldn't map, and a
  `SHAPE` to fill in with the vendor's ids, results and errors.
- `src/agentfixture_<name>/<name>.tools.json`: the captured schema (or a starter made from the engine's tools).
- `tests/test_flavour.py`: conformance, parity with the schema (allowing for `HIDE`) and a vendor-shaped error.
- `pyproject.toml` with the entry point, and a README.

When every captured tool name starts with `<name>_`, the prefix is stripped and the run exposes the vendor's
own names. The generated tests pass as generated; the guesses still need a human look.

## Capture a real server's tools

```bash
agentfixture capture --command "npx -y <some-mcp-server>" -o slack.tools.json   # stdio
agentfixture capture --url https://example.test/mcp -o tools.json                 # streamable HTTP
```

The file holds the server's `tools/list` (`name`, `description`, `inputSchema` for each tool) plus the server's
name and version and the date. It needs the `mcp` extra: `pip install 'agentfixture[mcp]'`. The server command
runs with your environment variables, so it can find its own credentials. Only the tools and the server's name and version are saved.

## Check parity

```bash
agentfixture parity myproject.flavours:slack --against slack.tools.json --exposed
agentfixture parity myproject.flavours:slack --against-command "npx -y <some-mcp-server>" --exposed --json
```

`TARGET` is `module:attribute` pointing at a component or flavour, or a class or function that returns one, or
the name of an installed component. The report lists missing tools, extra tools, and for each changed tool what
differs: the description (compared verbatim), and in the input schema the arguments, types, required
arguments, allowed values, nested items and argument descriptions. The exit code is 0 when everything matches,
1 on drift and 2 when the reference can't be read.

In tests:

```python
from agentfixture.parity import assert_parity

def test_matches_the_captured_server():
    assert_parity(slack, "tests/slack.tools.json", exposed=True)
```

`parity()` returns a `ParityReport` (`ok`, `missing`, `extra`, `changed`, `matched`, `to_dict()`) instead of
raising. `compare(a, b)` diffs any two tool lists.

## The worked example

`agentfixture.flavours.slack_compatible()` is Slack-compatible chat over the `Chat` engine. Its schema,
`agentfixture/flavours/schemas/slack.tools.json`, is **illustrative and hand-written**. It isn't the official
schema of any server, and the flavour isn't affiliated with or endorsed by Slack. Pass `schema=` to use one
you captured.

Results look like Slack's Web API: `{"ok": true, "channels": [...]}`, `{"ok": true, "channel": "C0...", "ts":
"1767603606.000001", "message": {...}}`, `{"ok": true, "messages": [...], "has_more": false}` and `{"ok": true,
"members": [...]}`. Channel ids look like `C0K3J9QW2ZP`, user ids `U0...`, direct-message channels `D0...`;
`ts` is the message's simulated send time with a per-message suffix. Mentions read `<@U0...>` both ways.
Errors are `{"ok": false, "error": "channel_not_found"}` (`not_in_channel`, `user_not_found`, `no_text`,
`invalid_arguments`). Channel names and handles still work as ids. `slack_compatible(vendor_shapes=False)`
returns the engine's results instead.

```bash
agentfixture parity agentfixture.flavours.slack:slack_compatible \
    --against src/agentfixture/flavours/schemas/slack.tools.json --exposed
```

## Microsoft Teams

`agentfixture.flavours.teams_compatible()` is Microsoft Teams-compatible chat over the `Teams` chat engine,
with Microsoft Graph-style tools and arguments. Its schema, `agentfixture/flavours/schemas/teams.tools.json`,
is **illustrative and hand-written**. It isn't the official schema of any server, and the flavour isn't
affiliated with or endorsed by Microsoft. Pass `schema=` to use one you captured.

| Tool (exposed as `teams_<tool>`) | Engine tool | Arguments |
|---|---|---|
| `list_joined_teams` | `list_teams` | |
| `list_channels` | `list_team_channels` | `team_id` → `team` |
| `list_channel_messages` | `read_channel` | `team_id` + `channel_id` → `channel`, `top` → `limit` |
| `get_channel_message` | `get_message` | `team_id` + `channel_id` → `channel`, `message_id` |
| `send_channel_message` | `post_message` | `team_id` + `channel_id` → `channel`, `content` → `text` |
| `reply_to_channel_message` | `reply_to_message` | `team_id` + `channel_id` → `channel`, `message_id`, `content` → `text` |
| `list_chats` | `list_chats` | |
| `list_chat_messages` | `read_dms` | `chat_id` → `with_person`, `top` → `limit` |
| `send_chat_message` | `send_dm` | `chat_id` → `to`, `content` → `text` |
| `list_team_members` | `list_team_members` | `team_id` → `team` |
| `list_users` | `list_people` | |

Results look like Microsoft Graph's: collections are `{"value": [...]}` and messages are `chatMessage`
objects (`id`, `replyToId`, `createdDateTime`, `from.user`, `body.content`, `channelIdentity` or `chatId`,
`mentions`). Team and user ids are GUIDs, channel ids look like `19:...@thread.tacv2`, chat ids like
`19:...@unq.gbl.spaces`, and message ids are millisecond timestamps. A user id works as a chat id. Errors are
`{"error": {"code": "NotFound", "message": ..., "innerError": {"code": "teamNotFound"}}}` (`Forbidden` when
you aren't a member, `BadRequest` otherwise). The engine's ids still work too: a team's name (`Support`), a
channel's name in its team (`general`) and handles (`dana`). Group chats, reactions and editing aren't offered.

With `teams_compatible(vendor_shapes=False)`, results and ids are the engine's: messages name their channel
`Support/general` and replies keep the id of the message they answer (`reply_to`).

The same component in `sim` and `real` mode:

```yaml
components:
  teams:
    component: agentfixture.flavours.teams:teams_compatible
    options:
      teams: {Support: [general, refunds]}
      members: {Support/refunds: [agent, priya]}    # channel keys are team/channel
    real:
      command: [npx, -y, "<a Teams MCP server>"]
      env: {TEAMS_TOKEN: "${TEAMS_TOKEN}"}
      strip_prefix: teams_          # the server's teams_send_channel_message becomes send_channel_message

profiles:
  test: {default: sim}
  prod: {default: real}
```

Both profiles expose `teams_send_channel_message` and the other tools under the same names. The built-in
`teams` component (`component: teams`) is still the plain `Teams` engine; the flavour is referenced by
`module:attribute`. Check the flavour against a real server before relying on it:

```bash
agentfixture capture --command "npx -y <a Teams MCP server>" -o teams.tools.json
agentfixture parity agentfixture.flavours.teams:teams_compatible --against teams.tools.json --exposed
```

## Salesforce-compatible CRM

`agentfixture.flavours.salesforce_compatible()` offers Salesforce-style tools over the `CRM` engine. Its
schema, `agentfixture/flavours/schemas/salesforce.tools.json`, is **illustrative and hand-written** in the
style of a Salesforce MCP server. It isn't the official schema of any server, and the flavour isn't affiliated
with or endorsed by Salesforce. Pass `schema=` to use one you captured; `map=` adds or changes entries and
`hide=` leaves out vendor tools the engine can't support.

| Vendor tool | CRM engine tool |
|---|---|
| `salesforce_search_objects` | `list_objects` |
| `salesforce_describe_object` | `describe_object` |
| `salesforce_query` | `query` |
| `salesforce_query_records` | `list_records` |
| `salesforce_search_all` | `search_records` |
| `salesforce_get_record` | `get_record` |
| `salesforce_create_record` | `create_record` |
| `salesforce_update_record` | `update_record` |
| `salesforce_delete_record` | `delete_record` (risk `destructive`) |
| `salesforce_convert_lead` | `convert_lead` |

The CRM has Account, Contact, Lead, Opportunity, Case, Task and Note records. Field names are snake_case
(`stage_name`), and tools also take Salesforce-style names (`StageName`). `query` takes a small SOQL subset:
`SELECT f1, f2 | COUNT() FROM Object [WHERE ...] [ORDER BY f [ASC|DESC] [NULLS FIRST|LAST]] [LIMIT n] [OFFSET n]`,
with `=`, `!=`, `<`, `<=`, `>`, `>=`, `LIKE`, `IN`, `NOT IN`, `AND`, `OR`, `NOT` and parentheses. The query is
parsed by agentfixture and run with every value bound as a parameter. Anything else (`*`, `GROUP BY`,
subqueries, relationship fields, a `;`) is refused with a `MALFORMED_QUERY` error.

Results look like Salesforce's REST API. Records carry `attributes` (`type`, `url`) and API field names
(`StageName`, `OwnerId`, `CreatedById`), numbers are numbers, and ids are 18 characters with the object's key
prefix (`001` Account, `003` Contact, `00Q` Lead, `006` Opportunity, `500` Case, `00T` Task, `002` Note, `005`
User) and a valid case-safe checksum. Queries return `{"totalSize", "done", "records"}`, `search_all` returns
`{"searchRecords": [...]}`, `search_objects` and `describe_object` return describe results (`keyPrefix`,
`fields` with `type`, `nillable`, `picklistValues`, `referenceTo`), writes return `{"id", "success": true,
"errors": []}` and `convert_lead` returns `{"leadId", "accountId", "contactId", "opportunityId", "success"}`.
Errors are `[{"message": ..., "errorCode": "INVALID_FIELD", "fields": []}]` (`MALFORMED_QUERY`, `INVALID_TYPE`,
`NOT_FOUND`, `REQUIRED_FIELD_MISSING`, `INVALID_FIELD_FOR_INSERT_UPDATE`, `INVALID_CROSS_REFERENCE_KEY`,
`FIELD_INTEGRITY_EXCEPTION`, `CANNOT_UPDATE_CONVERTED_LEAD`...). An id is accepted as 18 characters in any
case, as 15 characters, inside queries and WHERE clauses, and as the engine's own id (`acct_1`); people's
handles work as owner ids. Tools you add with `map=` get their ids mapped but keep the engine's result shape.
`salesforce_compatible(vendor_shapes=False)` returns the engine's records and ids (`acct_1`, snake_case
fields) and error codes instead.

The same component can run against the vendor's MCP server in another profile. The agent sees the same tool
names in both:

```yaml
components:
  salesforce:
    component: agentfixture.flavours.salesforce:salesforce_compatible
    options:
      accounts: [{id: acct_1, name: Acme Corp, industry: Manufacturing}]
      opportunities: [{name: Acme renewal, account_id: acct_1, stage_name: Prospecting, amount: "48000", close_date: "2026-03-31"}]
    real:
      command: [npx, -y, "<a Salesforce MCP server>"]
      env: {SALESFORCE_ACCESS_TOKEN: "${SF_ACCESS_TOKEN}"}
      strip_prefix: salesforce_      # the server's salesforce_query is offered as salesforce.query
profiles:
  test: {default: sim}
  prod:
    default: real
    policy: {require_approval: [{risk: destructive, approver: console}]}
```

In `sim` the run exposes `salesforce_query` from the flavour. In `real` the server's `salesforce_query` loses
its prefix and is offered under the component `salesforce`, so the agent again sees `salesforce_query`.
Policies use the flavour's metadata for the remote tools of the same name, so `salesforce_delete_record` keeps
its `destructive` risk. Check a real server's tools against the flavour first:

```bash
agentfixture capture --command "npx -y <a Salesforce MCP server>" -o salesforce.tools.json
agentfixture parity agentfixture.flavours.salesforce:salesforce_compatible --against salesforce.tools.json --exposed
```

The CRM has built-in checks: `crm.checks.no_deletes(run)`, `no_orphans(run)`, `closed_won_have_amount(run)`,
or `crm.checks.apply(run)` for all three. Deleted records are kept in the `deletions` table.

## Not yet

- **Vendor HTTP paths.** A flavour offers the vendor's MCP-style tools, not its REST API: an agent that calls
  `POST /api/chat.postMessage` or `/services/data/v60.0/query` with the vendor's SDK can't reach the virtual
  service yet. (For Slack, Teams and others, the [Backlot adapter](ADAPTERS.md) serves vendor-shaped HTTP APIs
  from a corpus.)
- Pagination cursors are always empty, and Slack's `ts` and Graph's message ids encode simulated time.

## Naming

Engines have generic names (`chat`, `crm`, `brokerage`). Flavours are named after the vendor and described as
"compatible with" the vendor, never as the vendor's own product.
