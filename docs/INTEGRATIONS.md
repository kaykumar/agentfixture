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

```bash
pip install "agentfixture[openai-agents]"
```

```python
tools = run.tools("openai-agents")      # a list of agents.FunctionTool
```

```python
import asyncio
from agents import Agent, Runner

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("support").with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}])).build()

with env.run() as run:
    agent = Agent(name="support", instructions="Refund $100 on ch_1.", tools=run.tools("openai-agents"))
    result = asyncio.run(Runner.run(agent, "Please refund me."))
    print(result.final_output)
    print([a.op for a in run.log if a.actor == "agent"])
```

- Each tool is a `FunctionTool` with the run's exact JSON schema in `params_json_schema`.
- `strict_json_schema` is `False` by default. Run schemas have optional fields and open objects, which OpenAI
  strict mode rejects. Pass `strict_json_schema=True` to turn strict mode on where it is safe: optional fields
  become nullable, and a `null` from the model means "use the default". Tools with open objects (such as
  `crm_create_record`'s `values`) stay non-strict.
- Other keyword arguments go to every `FunctionTool`, for example `run.tools("openai-agents", needs_approval=True)`.
- Bad JSON arguments come back to the model as an `invalid_arguments` error. They don't stop the run.
- The SDK installs a top-level package named `agents`. A module of your own called `agents.py` will clash with it.

## LangChain and LangGraph

<!-- langchain -->

## LlamaIndex

<!-- llamaindex -->

## CrewAI

<!-- crewai -->

## More frameworks

<!-- more -->

### Pydantic AI

```bash
pip install "agentfixture[pydantic-ai]"
```

```python
agent = Agent(model, tools=run.tools("pydantic-ai"))
```

```python
from pydantic_ai import Agent

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("support").with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}])).build()

with env.run() as run:
    agent = Agent("openai:gpt-5", instructions="Refund $100 on ch_1.", tools=run.tools("pydantic-ai"))
    print(agent.run_sync("Please refund me.").output)
    print([a.op for a in run.log if a.actor == "agent"])
```

- Each tool is built with `Tool.from_schema`, so the model sees the run's exact JSON schema.
- Pydantic AI skips its own argument validation for these tools. The run validates them and sends errors back as
  text.
- Keyword arguments go to `Tool.from_schema`, for example `run.tools("pydantic-ai", sequential=True)`.
- To test without a model, use `pydantic_ai.models.test.TestModel` or `FunctionModel`. Both work offline.

### Google ADK

```bash
pip install "agentfixture[google-adk]"
```

```python
agent = LlmAgent(name="support", model="gemini-2.5-flash", tools=run.tools("google-adk"))
```

```python
import asyncio
from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("support").with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}])).build()


async def main(run):
    agent = LlmAgent(name="support", model="gemini-2.5-flash", instruction="Refund $100 on ch_1.",
                     tools=run.tools("google-adk"))
    runner = InMemoryRunner(agent=agent, app_name="demo")
    session = await runner.session_service.create_session(app_name="demo", user_id="u")
    message = types.Content(role="user", parts=[types.Part(text="Please refund me.")])
    async for event in runner.run_async(user_id="u", session_id=session.id, new_message=message):
        if event.is_final_response():
            print(event.content.parts[0].text)


with env.run() as run:
    asyncio.run(main(run))
    print([a.op for a in run.log if a.actor == "agent"])
```

- Each tool is a `BaseTool`. Its function declaration carries the run's JSON schema in `parameters_json_schema`,
  the same way ADK declares MCP tools. If you turn off ADK's `JSON_SCHEMA_FOR_FUNC_DECL` feature, it uses a
  `google.genai.types.Schema` instead.
- A tool returns `{"result": "<json text>"}`, or `{"error": "<json text>"}` when the call fails.
- Keyword arguments go to every tool, for example `run.tools("google-adk", custom_metadata={...})`.

### smolagents

```bash
pip install "agentfixture[smolagents]"
```

```python
agent = CodeAgent(tools=run.tools("smolagents"), model=model)
```

```python
from smolagents import CodeAgent, InferenceClientModel

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("support").with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}])).build()

with env.run() as run:
    agent = CodeAgent(tools=run.tools("smolagents"), model=InferenceClientModel())
    print(agent.run("Refund $100 on charge ch_1."))
    print([a.op for a in run.log if a.actor == "agent"])
```

- Each tool is a generated `Tool` subclass. `inputs` come from the JSON schema. `forward` has a real signature,
  so code can call `payments_get_charge("ch_1")` or `payments_get_charge(charge_id="ch_1")`.
- Tools return a string (`output_type = "string"`) holding JSON. Code agents should `json.loads` it.
- Optional fields are `nullable` and default to `None`, so the run applies its own default. smolagents' code
  prompt lists them without marking them optional.
- smolagents has fewer types than JSON Schema. A field with several types gets a list of types. Unknown
  constructs become `"any"`. The run still checks the real arguments.
- Tool and argument names that aren't Python identifiers (`with-dash`, `from`) get safe names (`with_dash`,
  `from_`). The tool maps them back before calling the run.
- Works with `ToolCallingAgent` too.

### OpenAI Responses API

No extra install.

```python
tools = run.tools("openai-responses")   # [{"type": "function", "name": ..., "parameters": ..., "strict": False}]
```

```python
import json
from openai import OpenAI

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("support").with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}])).build()
client = OpenAI()

with env.run() as run:
    tools = run.tools("openai-responses")
    items = [{"role": "user", "content": "Refund $100 on charge ch_1."}]
    while True:
        response = client.responses.create(model="gpt-5", input=items, tools=tools)
        calls = [i for i in response.output if i.type == "function_call"]
        if not calls:
            print(response.output_text)
            break
        items += response.output
        for call in calls:
            result = run.handle(call.name, json.loads(call.arguments))
            items.append({"type": "function_call_output", "call_id": call.call_id, "output": result.content})
```

- Chat Completions uses the built-in `"openai"` format. The Responses API wants a flat shape, which is this one.
- `strict` is `False` for the same reason as in the Agents SDK: run schemas aren't strict-compatible.

## pytest

<!-- pytest -->

## Adding a framework

Adapters live in `src/agentfixture/integrations/<name>.py` and expose `tools(run, *, include_world_tools=True,
**options)`. Register the format name in `FRAMEWORKS` in `integrations/__init__.py`. A separate package can
register one through the `agentfixture.integrations` entry-point group instead. Build on
`agentfixture.integrations.agent_tools(run)`, which gives one thread-safe callable per tool, and `args_model()`,
which turns an input schema into a pydantic model.
