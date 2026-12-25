# Agent frameworks

Your agent keeps its framework. agentfixture hands it the virtual world in one line, or with no code at all.

```python
with env.run() as run:
    tools = run.tools("langchain")     # that framework's own tool objects, wired to this run
```

Every adapter calls the same live run, so the action log, checks, the policy and simulated people work
exactly as they do with `run.handle()`. Tool errors come back to the model as text (`{"error": ..., "message":
...}`), never as exceptions, so the agent can react. `agentfixture.integrations.available()` lists every format.

<!-- Sections below are filled in per framework. Keep each one: install line, the one-liner, a short complete
example, and anything that framework does differently. -->

## No code: MCP

<!-- mcp -->

Any MCP client can use agentfixture's tools. There are two ways in.

**Point a client at your project, with no code.** `agentfixture connect` adds agentfixture to the client's MCP
config. Other servers in the file stay as they are.

```bash
pip install "agentfixture[mcp]"
agentfixture connect claude-code      # writes .mcp.json
agentfixture connect cursor           # writes .cursor/mcp.json
agentfixture connect vscode           # writes .vscode/mcp.json (VS Code uses "servers", not "mcpServers")
agentfixture connect claude-desktop   # writes the user's claude_desktop_config.json
agentfixture connect windsurf         # prints the entry to paste
```

The entry starts `agentfixture mcp --config agentfixture.yaml --report .agentfixture/mcp-run.jsonl` over stdio,
with the Python you ran `connect` from. Each session gets a fresh run, and the run is saved to the report file
when the client stops the server. Options:

- `--config PATH` and `--profile NAME`: which world to serve (defaults: `agentfixture.yaml`, then
  `$AGENTFIXTURE_PROFILE`, else `test`).
- `--name NAME`: the server's name in the client (default `agentfixture`).
- `--report PATH` or `--no-report`.
- `--use-path`: start `agentfixture` from `PATH` instead of this Python. Paths in the entry are absolute either way.
- `--print`: show the entry and write nothing. `--remove`: take it out again.

Then:

- **Claude Code** asks you to approve the server the next time it starts in the folder. The tools show up as
  `mcp__agentfixture__<tool>`.
- **Claude Agent SDK** reads `.mcp.json` through the `project` setting source. It's on by default for `query()`;
  if you set `setting_sources`, include `"project"`. Allow the tools with `allowed_tools=["mcp__agentfixture__*"]`.
- **Cursor** lists the server under its MCP settings. **VS Code** lists it in its MCP servers view.

`connect` won't write a project file that resolves outside the project folder, and it stops if the file isn't
plain JSON (VS Code allows comments): use `--print` and paste the entry yourself.

**Serve a live run from your code.** `agentfixture mcp` makes its own run in another process. To serve the run
you are holding, so calls land in its log, checks and policy, use `run.serve_mcp()`:

```python
with env.run() as run:
    server = run.tools("mcp")          # {"type": "http", "url": "http://127.0.0.1:<port>/mcp"}
    ...                                # hand it to any MCP-capable framework
```

`run.serve_mcp(host="127.0.0.1", port=0)` returns the URL directly. The server runs in a background thread,
speaks streamable HTTP, and stops with `run.stop()`. Calling it again returns the same URL. It needs `mcp` 1.8 or
later (1.x or 2.x). On a loopback address it only accepts local `Host` and `Origin` headers, so a web page can't
reach it. Some ways to use the URL:

```python
ClaudeAgentOptions(mcp_servers={"agentfixture": run.tools("mcp")})                       # Claude Agent SDK
MultiServerMCPClient({"agentfixture": {"transport": "streamable_http", "url": url}})     # LangChain MCP adapters
MCPServerStreamableHttp(params={"url": url})                                            # OpenAI Agents SDK
```

## Claude Agent SDK

<!-- claude-agent-sdk -->

```bash
pip install "agentfixture[claude-agent-sdk]"
```

`run.tools("claude-agent-sdk")` gives `{"agentfixture": server}`, an in-process SDK MCP server built with
`create_sdk_mcp_server`. Pass it straight to `ClaudeAgentOptions`:

```python
from claude_agent_sdk import ClaudeAgentOptions, query
from agentfixture.integrations.claude_agent_sdk import allowed_tools

with env.run() as run:
    options = ClaudeAgentOptions(mcp_servers=run.tools("claude-agent-sdk"), allowed_tools=allowed_tools(run))
    async for message in query(prompt="Handle the refund request in Teams.", options=options):
        ...
    print(run.report())
```

Each tool keeps its name, description and JSON schema. Claude sees it as `mcp__agentfixture__<tool>`;
`allowed_tools(run)` lists those names, or use `"mcp__agentfixture__*"`. Tool errors come back as `is_error`
results. The SDK checks arguments against the schema before a call reaches the run, so a call with bad arguments
is rejected without an entry in the log. Options: `name="..."` renames the server (and the `mcp__<name>__` prefix),
and `include_world_tools=False` leaves out `world_wait` and `world_time`.

With no code at all, `agentfixture connect claude-code` writes `.mcp.json`, which the SDK loads through the
`project` setting source (see above).

**The `anthropic` SDK's tool runner.** `run.tools("anthropic-tool-runner")` gives runnable tools for
`client.beta.messages.tool_runner(...)` (`pip install "agentfixture[anthropic-tool-runner]"`). Pass
`asynchronous=True` for `AsyncAnthropic`. Tool errors reach Claude with `is_error`.

```python
runner = client.beta.messages.tool_runner(model="claude-opus-5-5", max_tokens=4096, messages=[...],
                                          tools=run.tools("anthropic-tool-runner"))
final = runner.until_done()
```

## OpenAI Agents SDK

<!-- openai-agents -->

## LangChain and LangGraph

<!-- langchain -->

## LlamaIndex

<!-- llamaindex -->

## CrewAI

<!-- crewai -->

## More frameworks

<!-- more -->

## pytest

<!-- pytest -->

## Adding a framework

Adapters live in `src/agentfixture/integrations/<name>.py` and expose `tools(run, *, include_world_tools=True,
**options)`. Register the format name in `FRAMEWORKS` in `integrations/__init__.py`. A separate package can
register one through the `agentfixture.integrations` entry-point group instead. Build on
`agentfixture.integrations.agent_tools(run)`, which gives one thread-safe callable per tool, and `args_model()`,
which turns an input schema into a pydantic model.
