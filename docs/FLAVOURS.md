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

`flavour(engine, vendor, *, tools=None, map=None, descriptions=None, name=None, hide=None, examples=None)`:

| Argument | What it does |
|---|---|
| `engine` | An engine component instance. The flavour works on its own copy. |
| `vendor` | The vendor's name. The component name defaults to it (lowercase, `_` for other characters). |
| `tools` | The vendor's tool specs, usually `from_mcp_schema(...)`. The flavour then offers exactly these tools, with their descriptions and schemas copied verbatim. |
| `map` | Vendor tool name to engine tool (forms below). Vendor tools with the same name as an engine tool need no entry. |
| `descriptions` | Replace some tool descriptions. |
| `hide` | Tool names to leave out: vendor tools the engine can't support, or engine tools the vendor doesn't have. |
| `name` | The component name in the run. The run exposes each tool as `<name>_<tool>`. |
| `examples` | Example calls for `conformance()`. By default, the engine's examples translated to vendor names. |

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
- Results are the engine's results.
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

```bash
agentfixture parity agentfixture.flavours.slack:slack_compatible \
    --against src/agentfixture/flavours/schemas/slack.tools.json --exposed
```

## Naming

Engines have generic names (`chat`, `crm`, `brokerage`). Flavours are named after the vendor and described as
"compatible with" the vendor, never as the vendor's own product.
