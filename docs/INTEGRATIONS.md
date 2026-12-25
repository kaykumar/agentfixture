# Agent frameworks

Your agent keeps its framework. agentfixture hands it the virtual world in one line, or with no code at all.

```python
with env.run() as run:
    tools = run.tools("langchain")     # that framework's own tool objects, wired to this run
```

Every adapter calls the same live run, so the action log, checks, the policy and simulated people work
exactly as they do with `run.handle()`. Tool errors come back to the model as text (`{"error": ..., "message":
...}`), never as exceptions, so the agent can react. `agentfixture.integrations.available()` lists every format.

## No code: MCP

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

```bash
pip install "agentfixture[langchain]" langchain    # or "agentfixture[langgraph]"
```

```python
tools = run.tools("langchain")    # "langgraph" gives the same tools
```

You get `StructuredTool` objects (langchain-core) with a sync and an async function. Each one carries the run's
exact JSON schema, so the model sees the same argument names the run checks.

```python
from langchain.agents import create_agent

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("refunds").with_(Payments()).build()

with env.run() as run:
    agent = create_agent(model, run.tools("langchain"))    # model: any chat model that can call tools
    agent.invoke({"messages": [("user", "Refund charge ch_1 in full")]})
    run.check(run["payments"].refunds.count() == 1, "one refund")
```

The same tools work in LangGraph's `ToolNode`, in your own graph, and with `ainvoke`.

- LangChain does not validate the arguments. The run does, and a bad call comes back as an error in the
  `ToolMessage` text. The message status stays `"success"`.
- `tool.invoke()` takes a dict, a tool call, or a JSON string. A plain string fills a tool's only argument.
- Arguments named `config`, `run_manager` or `callbacks` work, even though `StructuredTool` uses those names itself.
- `langgraph.prebuilt.create_react_agent` still works but is deprecated. Use `langchain.agents.create_agent`.
- Run `ToolNode` inside a graph. Called on its own, recent LangGraph raises "Missing required config key".
- `options` go to every `StructuredTool`, e.g. `run.tools("langchain", tags=["eval"])`.

## LlamaIndex

```bash
pip install "agentfixture[llamaindex]"
```

```python
tools = run.tools("llamaindex")
```

You get `FunctionTool` objects with a sync and an async function and a `fn_schema` model. The schema LlamaIndex
sends to the model is the run's own.

```python
from llama_index.core.agent.workflow import FunctionAgent

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("refunds").with_(Payments()).build()

async def main():
    with env.run() as run:
        agent = FunctionAgent(tools=run.tools("llamaindex"), llm=llm)    # llm: any function-calling LLM
        await agent.run(user_msg="Refund charge ch_1 in full")
        run.check(run["payments"].refunds.count() == 1, "one refund")
```

- LlamaIndex calls the function without validating. The run validates. A tool error is the `ToolOutput` text,
  and `is_error` stays `False`.
- `fn_schema` is still a working pydantic model. Its `model_json_schema()` returns the run's exact schema.
- An argument whose name isn't a Python identifier (say `with-dash`) becomes a field such as `field_0` in
  `fn_schema`. The model uses the real name. If you call the tool with the field name, it is mapped back.
- `options` go to every `ToolMetadata`, e.g. `run.tools("llamaindex", return_direct=True)`.

## CrewAI

```bash
pip install "agentfixture[crewai]"       # CrewAI supports Python 3.10 to 3.13
```

```python
Agent(role="Support agent", goal="...", backstory="...", tools=run.tools("crewai"))
```

```python
from crewai import Agent, Crew, Task
from agentfixture import Env

env = Env.from_config("agentfixture.yaml")
with env.run() as run:
    support = Agent(role="Support agent", goal="Resolve refund requests within policy",
                    backstory="You work at Acme.", tools=run.tools("crewai"), llm="openai/gpt-4o-mini")
    task = Task(description="Handle the refund request in the inbox.", expected_output="What you did.",
                agent=support)
    Crew(agents=[support], tasks=[task]).kickoff()
    print(run.report())
```

- Each tool is a `crewai.tools.BaseTool`. Its `args_schema` is a pydantic model of the tool's input schema.
- CrewAI caches tool results by default. These tools turn that off, because the world changes between calls.
- Options go to every tool: `run.tools("crewai", max_usage_count=5)`.
- Arguments CrewAI rejects against `args_schema` come back to the agent as CrewAI's own error text.

## More frameworks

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

### Haystack

```bash
pip install "agentfixture[haystack]"
```

```python
tools = run.tools("haystack")
```

You get `haystack.tools.Tool` objects. `parameters` is the run's exact JSON schema.

```python
from haystack.components.agents import Agent
from haystack.dataclasses import ChatMessage

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("refunds").with_(Payments()).build()

with env.run() as run:
    agent = Agent(chat_generator=generator, tools=run.tools("haystack"))    # generator: any chat generator with tools
    agent.run(messages=[ChatMessage.from_user("Refund charge ch_1 in full")])
    run.check(run["payments"].refunds.count() == 1, "one refund")
```

- On Haystack 3 each tool also has an `async_function`, so `Agent.run_async` doesn't block. Haystack 2 has no
  such field, and the tools are sync only.
- Haystack 3 removed `ToolInvoker`; use `Agent`. On Haystack 2, `ToolInvoker(tools=run.tools("haystack"))` works.
- A tool error is the tool's text result. Haystack's own `error` flag stays `False`.
- The tools can't be serialized with `to_dict()`, so a pipeline that holds them can't be saved to YAML.
- `options` go to every `Tool`, e.g. `outputs_to_state`.

### Semantic Kernel

```bash
pip install "agentfixture[semantic-kernel]"
```

```python
kernel.add_plugin(run.tools("semantic-kernel"))
```

You get one `KernelPlugin` named `agentfixture`, with a function per tool. Each parameter carries the run's JSON
schema for that argument, which is what Semantic Kernel sends to the model.

```python
from semantic_kernel import Kernel
from semantic_kernel.connectors.ai.function_choice_behavior import FunctionChoiceBehavior
from semantic_kernel.connectors.ai.prompt_execution_settings import PromptExecutionSettings
from semantic_kernel.contents import ChatHistory

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("refunds").with_(Payments()).build()

async def main():
    with env.run() as run:
        kernel = Kernel()
        kernel.add_plugin(run.tools("semantic-kernel"))
        history = ChatHistory()
        history.add_user_message("Refund charge ch_1 in full")
        settings = PromptExecutionSettings(function_choice_behavior=FunctionChoiceBehavior.Auto())
        await chat.get_chat_message_content(history, settings, kernel=kernel)    # chat: any chat completion service
        run.check(run["payments"].refunds.count() == 1, "one refund")
```

- The model sees names like `agentfixture-payments_get_charge`. Pass `plugin_name="shop"` to change the prefix.
- Semantic Kernel fills parameters named `kernel`, `service`, `execution_settings` and `arguments` itself. Tool
  arguments with those names get a trailing underscore (`kernel_`). Names Semantic Kernel rejects get their odd
  characters replaced with `_` (older releases also reject dashes). The run always gets the original names.
- Semantic Kernel checks required arguments before the call and tells the model what's missing.
- The functions are async. Call them through `kernel.invoke(...)` or `await function.invoke(kernel, ...)`.

### DSPy

```bash
pip install "agentfixture[dspy]"
```

```python
tools = run.tools("dspy")
```

You get `dspy.Tool` objects. Their `args` are the run's JSON schema per argument.

```python
import dspy

from agentfixture import Env
from agentfixture.components import Payments

env = Env.builder("refunds").with_(Payments()).build()
dspy.configure(lm=lm)    # lm: any dspy.LM

with env.run() as run:
    agent = dspy.ReAct("request -> outcome", tools=run.tools("dspy"))
    agent(request="Refund charge ch_1 in full")
    run.check(run["payments"].refunds.count() == 1, "one refund")
```

- DSPy checks each argument against its schema before the call. If you call a tool yourself with a bad
  argument, it raises `ValueError`. Inside `ReAct`, the model gets that error as text.
- An optional argument with no default gets `"default": null`, so DSPy doesn't mark it required.
- `acall` runs the same sync function. Run calls are fast, so this rarely matters.
- Works with both `ReAct` styles: one tool per turn (DSPy 3.0 to 3.4) and native tool calls with `submit` (3.5+).

### AutoGen (autogen-agentchat)

```bash
pip install "agentfixture[autogen]" "autogen-ext[openai]"     # or the model client you use
```

```python
AssistantAgent("support", model_client=client, tools=run.tools("autogen"))
```

```python
import asyncio
from autogen_agentchat.agents import AssistantAgent
from autogen_ext.models.openai import OpenAIChatCompletionClient
from agentfixture import Env

async def main():
    env = Env.from_config("agentfixture.yaml")
    with env.run() as run:
        agent = AssistantAgent("support", model_client=OpenAIChatCompletionClient(model="gpt-4o-mini"),
                               tools=run.tools("autogen"), reflect_on_tool_use=True)
        await agent.run(task="Handle the refund request in the inbox.")
        print(run.report())

asyncio.run(main())
```

- Each tool is an `autogen_core.tools.BaseTool`. Its `schema` is the tool's own JSON schema, not one rebuilt
  from a pydantic model.
- Tool errors come back as ordinary results (`is_error` is false), so the model reads the error text.
- For offline tests, `autogen_ext.models.replay.ReplayChatCompletionClient` can script the tool calls.

### AG2

```bash
pip install "agentfixture[ag2]"          # AG2 1.x needs Python 3.11 or newer
```

```python
Agent("support", config=config, tools=run.tools("ag2"))                    # AG2 1.x: import ag2
run.tools("ag2", caller=assistant, executor=user_proxy)                     # AG2 Classic: import autogen
```

```python
import asyncio
from ag2 import Agent
from agentfixture import Env

async def main(config):          # your AG2 model config
    env = Env.from_config("agentfixture.yaml")
    with env.run() as run:
        agent = Agent("support", "You resolve refund requests.", config=config, tools=run.tools("ag2"))
        reply = await agent.ask("Handle the refund request in the inbox.")
        print(reply.body, run.report(), sep="\n")
```

- AG2 1.x (`pip install ag2`, `import ag2`): each tool is an `ag2.tools.FunctionTool` with the tool's own JSON
  schema. `timeout=` and `middleware=` are passed to every tool.
- AG2 Classic (`pip install "ag2<1"`, `import autogen`, `ConversableAgent`): pass `caller=` (the agent whose LLM
  proposes calls) and `executor=` (the agent that runs them). You get `autogen.tools.Tool` objects back. Without
  them you get the tools to register yourself.
- `ag2` 1.x no longer ships the `autogen` import name, so it installs alongside `autogen-agentchat`. AG2 Classic
  and AG2 1.x are the same distribution and can't be installed together.

### Agno

```bash
pip install "agentfixture[agno]" openai     # or the model provider you use
```

```python
Agent(model=model, tools=run.tools("agno"))
```

```python
from agno.agent import Agent
from agno.models.openai import OpenAIChat
from agentfixture import Env

env = Env.from_config("agentfixture.yaml")
with env.run() as run:
    agent = Agent(model=OpenAIChat(id="gpt-4o-mini"), tools=run.tools("agno"))
    agent.run("Handle the refund request in the inbox.")
    print(run.report())
```

- Each tool is an `agno.tools.Function` with the tool's own JSON schema as `parameters`. `agent.arun()` works too.
- Options go to every `Function`: `run.tools("agno", requires_confirmation=True)`.
- Arguments named `agent`, `team` or `run_context` reach the tool as the model sent them; Agno doesn't inject
  its own objects into these tools.

### Strands Agents

```bash
pip install "agentfixture[strands]"
```

```python
Agent(model=model, tools=run.tools("strands"))
```

```python
from strands import Agent
from agentfixture import Env

env = Env.from_config("agentfixture.yaml")
with env.run() as run:
    agent = Agent(tools=run.tools("strands"))        # Strands' default model is Amazon Bedrock
    agent("Handle the refund request in the inbox.")
    print(run.report())
```

- Each tool is a `strands.tools.PythonAgentTool` with an explicit tool spec: the tool's JSON schema is
  `inputSchema.json`. No `@tool` decorator is involved.
- Tool errors come back with `status: "error"` and the error text, so the model sees what went wrong.
- `agent.tool.payments_get_charge(charge_id="ch_1")` calls a tool directly, through Strands.

## Inspect AI

```bash
pip install "agentfixture[inspect-ai]"
```

**No code: scenario files as an Inspect task.** The `agentfixture/scenario` task makes one sample per scenario
file. Each sample gets a fresh run, Inspect's `react()` agent with the run's tools, and a score from the
scenario's checks:

```bash
inspect eval agentfixture/scenario -T path=examples/scenarios/refund_over_limit.yaml --model anthropic/claude-opus-5-5
inspect eval agentfixture/scenario -T path=examples/scenarios/ --epochs 3      # every scenario in a folder
inspect eval agentfixture/scenario -T path=a.yaml,b.yaml -T seed=42 --model ...
```

Inspect finds the task through the `inspect_ai` entry point that agentfixture installs. Task options (`-T`):
`path` (a file, a folder, or several separated by commas), `seed`, `message_limit` (default 100),
`include_world_tools`, `until_idle`, `egress_guard` and `allow_hosts`.

**From Python.** `scenario_task()` builds the same task and lets you choose the agent:

```python
from inspect_ai import eval, task
from inspect_ai.agent import react

from agentfixture.integrations.inspect_ai import scenario_task

@task
def refunds():
    return scenario_task("scenarios/refund_over_limit.yaml", "scenarios/vendor_wire.yaml",
                         solver=lambda tools: react(tools=tools, attempts=2), epochs=3)

eval(refunds(), model="openai/gpt-5")
```

- **Samples.** The input is the scenario's `description`, written as the agent's instructions. The metadata has
  the scenario's name, path, seed and check names. The sample id is the scenario's name. `scenario_dataset()`
  builds these samples for a task of your own. You can also pass `Scenario` objects instead of paths.
- **The solver.** `scenario_solver()` starts a run for each sample and epoch. The seed is the scenario's `seed`,
  or `seed=`, plus `epoch - 1`. When the agent finishes, the solver runs the world until idle, so people still
  reply and timed events still fire before the checks run (`until_idle=False` turns this off). It then stops the
  run. This happens even if the agent errors or hits a limit. `solver=` takes:
  - `None` (the default): `react(tools=<the run's tools>)`.
  - A function that takes the tools and returns an Agent or Solver, for example
    `lambda tools: react(tools=tools, submit=False)`. The tools only exist once the sample starts, so you can't
    pass an agent you already built. That raises a `TypeError` saying so.
  - A Solver, or a list of solvers, such as `generate()` or a solver of your own. It gets the tools in
    `state.tools`, as with `use_tools()`.
- **The scorer.** `scenario_scorer()` scores a sample `{"passed": 1.0 if every check passed, else 0.0,
  "checks_passed": <fraction of checks that passed>}`, with `mean` and `stderr` metrics. The explanation lists
  the failing checks. The score's metadata has the run's full report (checks, findings, every action), a
  timeline of what changed, and the number of agent actions and errors. The solver keeps the report in
  `state.store["agentfixture:report"]`, so `inspect score` can score a saved log again without the run. Name
  the scorer when you do (`inspect score LOG --scorer agentfixture/scenario_scorer`): Inspect records the
  scorer's name in the log without its package prefix, so it can't find it on its own.
- **The report in the transcript.** The report text is added to each sample's transcript as an info event, so
  you can read it in `inspect view`.
- **Message limit.** `react()` keeps asking the model to continue until it calls `submit()`. `message_limit`
  (default 100) stops an agent that never finishes. Pass `message_limit=None` to use Inspect's own limits.
  Other keyword arguments (`epochs`, `time_limit`, `name`, ...) go to `Task`.
- **The egress guard is off by default.** Inspect runs many samples at once in one process, and it calls the
  model API from that same process. A scenario's `egress`/`deny_egress` guard patches the whole process's
  sockets, so it would block those calls, and only one guarded run can be active at a time. The tools are
  virtual and make no network calls either way. `egress_guard=True` keeps the guard. Guarded samples then run one
  at a time, and you must add your model provider's host to the allow-list with
  `allow_hosts=["api.anthropic.com"]`.
- People with `mode: llm` need `llm=your_function`, as with `Scenario.build(llm=...)`.

**Just the tools.** `run.tools("inspect-ai")` (or `"inspect"`) gives a list of Inspect `Tool` objects for an
agent or solver of your own:

```python
from inspect_ai.agent import react

with env.run() as run:
    agent = react(tools=run.tools("inspect-ai"))
```

- Each tool is built with `ToolDef` from the tool's JSON schema. Inspect requires a description for every
  parameter, so a parameter without one gets its name as its description. Other keyword arguments go to every
  `ToolDef`, for example `run.tools("inspect-ai", parallel=True)`. Calls are serialised by the run's lock either
  way.
- The async tool runs the run's synchronous call in a worker thread (`asyncio.to_thread`), so the default asyncio
  backend is needed (not trio).
- Tool errors are raised as `ToolError` with the usual `{"error": ..., "message": ...}` text. Inspect's agents
  give the model that text as an error result, and the call shows as an error in the transcript.
- Inspect checks arguments against the schema before a call reaches the run. A call with bad arguments goes back
  to the model as a parsing error, with no entry in the run's log.

## OpenEnv: RL training and evals

[OpenEnv](https://github.com/meta-pytorch/OpenEnv) is the environment standard TRL, torchforge and others train
against. Any scenario file or `agentfixture.yaml` can be served as an OpenEnv environment, or exported as an
OpenEnv package and pushed to the Hugging Face Hub like other OpenEnv environments.

```bash
pip install "agentfixture[openenv]"        # OpenEnv 1.2 or later; needs Python 3.11+
agentfixture openenv serve examples/scenarios/refund_over_limit.yaml --port 8000
```

```python
from agentfixture.integrations.openenv import AgentFixtureEnv, CallToolAction, finish

with AgentFixtureEnv(base_url="http://127.0.0.1:8000").sync() as env:
    first = env.reset(seed=7).observation              # .task, .tools (JSON schemas), .notifications
    result = env.step(CallToolAction(tool_name="email_list_inbox", arguments={}))
    result.observation.result                          # the tool's JSON result
    result = env.step(finish("Refunded $500 after approval."))
    result.done, result.reward                         # True, 0.83 (5 of 6 checks passed)
```

In process, without a server, use the environment class itself. `create_app(world, **options)` gives the
FastAPI app, for `uvicorn` or your own server, and `serve_in_thread(world)` serves it from a background thread:

```python
from agentfixture.integrations.openenv import AgentFixtureEnvironment, CallToolAction

env = AgentFixtureEnvironment("scenarios/refund_over_limit.yaml", max_steps=30)
obs = env.reset(seed=7)
obs = env.step(CallToolAction(tool_name="world_wait", arguments={"minutes": 20}))
env.close()                                            # stops the run
```

- **Actions** are OpenEnv's own tool-calling actions: `CallToolAction(tool_name=..., arguments={...})` calls one
  of the world's tools, `ListToolsAction()` lists them. Because they are the standard ones, OpenEnv's
  `MCPToolClient` and `GenericEnvClient` work too, and the server's `/mcp` endpoint serves the tools over MCP.
  `AgentFixtureEnv` is the typed client, with every field below.
- **`reset(seed=..., episode_id=...)`** starts a fresh run. The observation has `task` (the scenario's
  `description`, or `--task`), `tools` (every tool with its JSON schema, plus `world_finish`), `notifications`
  (what people did before the start, such as the customer's first email), `time`, `seed` and `max_steps`.
  Without a seed, the first episode uses the scenario's seed and later ones count up from it.
- **`step(action)`** calls the tool through `run.handle()`, so simulated time moves and people act exactly as in
  any other run. The observation has `result` (the tool's JSON result, or text), `is_error` and `error` when the
  tool failed (OpenEnv's category: `tool_not_found`, `invalid_args` or `execution_error`), `notifications` for
  what other people did during the step, `time` and `step`. A failed tool call is an observation, not an error.
- **The episode ends** when the agent calls `world_finish` (`finish(summary)` makes the action), after
  `max_steps` tool calls (default 50, `--max-steps 0` for none), when simulated time passes `max_minutes`, or when
  `done_when(run)` returns true. `end_reason` says which: `finished`, `max_steps`, `time_limit` or `world`.
  The world then runs on for `settle_minutes` (default 1440, as `agentfixture scenario run` does) so pending
  replies and scheduled events happen before the checks are scored. Steps after the end return `done` and an
  error until the next `reset()`.
- **Reward** comes on the last step: the share of the world's checks that passed (`checks` lists them). If a
  `critical` check fails or errors, or the egress guard blocked a connection, the reward is
  `critical_failure_reward` (default 0.0; pass -1.0 to punish it harder). A world without checks scores 1.0.
  Earlier steps get 0.0. `reward_fn(run, report)` replaces the whole calculation.
- **Shaping**, off by default: with `shaping=w`, each earlier step gets `w` times the change in the share of
  checks passing (potential-based, so it doesn't change which behaviour is best).
- **`state`** has the episode id, step count, seed, whether it's done, the reward, the simulated time and a
  summary of the action log (`actions`: time, actor, tool, error for every entry).
- **Sessions.** Each WebSocket session gets its own environment and run, so concurrent sessions never share
  state (`max_concurrent_envs`, default 8; `--max-sessions`). Closing the session, or stopping the server, stops
  its run. A world's egress rules still apply: one guard covers every live session in the server process, and a
  blocked connection is recorded in the run of the session whose step made it.
- A tool call before any `reset()` starts an episode, so plain MCP clients can use the tools directly. Each
  stateless `POST /mcp` without an OpenEnv session gets a fresh world.

Options are the same on `AgentFixtureEnvironment`, `create_app`, `serve` and the CLI: `max_steps`,
`max_minutes`, `settle_minutes`, `critical_failure_reward` (`--critical-reward`), `shaping`, `task`, `seed`,
`profile` (for configs), and in Python also `reward_fn` and `done_when`. A file is read as a config when it's
named `agentfixture.yaml` (`.yml`, `.json`) or has a `profiles:` key; otherwise it's a scenario.

**Export and publish.** `agentfixture openenv export` writes a standard OpenEnv environment package with a copy
of the world:

```bash
agentfixture openenv export examples/scenarios/refund_over_limit.yaml -o envs/acme_refunds
cd envs/acme_refunds
openenv validate . --level static --skip-build
openenv push                                  # to the Hugging Face Hub, as <you>/acme_refunds
```

The package has `openenv.yaml` (with the tool names declared), `pyproject.toml` and `server/requirements.txt`
pinning `agentfixture[openenv]` to this version (`--requirement SPEC` to use another, such as a git URL),
`server/app.py` (which calls `create_app` with the options you gave), `server/Dockerfile`, a smoke-test plan in
`validation/runtime.json`, a README with Hugging Face Space front matter, the world in `world/`, and
`client.py` with the typed client under the names OpenEnv's `AutoEnv` looks for (`AcmeRefundsEnv`,
`AcmeRefundsAction`). `--name` sets the environment name and `--force` replaces a non-empty directory.

## Tested with Claude

`tests/live` runs each framework above (all but the OpenAI formats and MCP) as a real agent on a small scenario
(`tests/live/shipping_note.yaml`: read an email, post the order number in Slack), with Claude as the model.

```bash
AGENTFIXTURE_LIVE=real pytest tests/live    # the Claude API: needs ANTHROPIC_API_KEY, a few cents per framework
AGENTFIXTURE_LIVE=fake pytest tests/live    # a local stand-in for the API: free and offline
```

`AGENTFIXTURE_LIVE_MODEL` picks the model (default `claude-opus-5-5`). Frameworks that aren't installed are
skipped. The stand-in (`tests/live/fake_anthropic.py`) plays a model that solves the scenario. It answers with
JSON or a stream, keeps message threads, starts each reply with a thinking block, and rejects requests the way
Claude Opus 5.5 does: sampling parameters, disabled or budgeted thinking, forced tool choice, tool calls left
unanswered and edited thinking blocks. The [Live workflow](https://github.com/kaykumar/agentfixture/blob/main/.github/workflows/live.yml)
runs the stand-in on every push and pull request, and the real API weekly and on demand when the
`ANTHROPIC_API_KEY` secret is set.

Things the suite found that you need to know when you run these frameworks on Claude Opus 5.5 or later. None of
them is in agentfixture's adapters; they're between the framework and the model:

| Framework | What happens | What to do |
|---|---|---|
| smolagents | `ToolCallingAgent` forces a tool call (`tool_choice="required"`), which the model rejects | `LiteLLMModel(model_id="anthropic/...", drop_params=True)` |
| DSPy | If the model stops without calling `submit`, `ReAct` retries with a forced `submit` call, which the model rejects | Usually the model calls `submit` itself. If you hit this, give `ReAct` more `max_iters` |
| AutoGen | `autogen-ext`'s Anthropic client always sends `temperature`, which the anthropic SDK 2.x and the model reject. Its model table also doesn't know newer Claude models, so it assumes they can't call tools | No fix yet for `temperature`. For the table, pass `model_info=ModelInfo(function_calling=True, ...)` |
| CrewAI | `crewai[anthropic]` pins an old anthropic SDK (0.73) | Keep CrewAI in its own environment if you also need anthropic 2.x |

With the stand-in, the OpenAI Agents SDK (through LiteLLM), LlamaIndex, Semantic Kernel, DSPy and CrewAI don't send
Claude's thinking blocks back in later turns, and smolagents replays tool calls as text. The runs still work,
but the model loses its earlier reasoning between turns.

## pytest

The plugin loads by itself once agentfixture is installed. Put `agentfixture.yaml` in the project root and ask
for the `run` fixture:

```python
def test_big_refunds_need_approval(run):          # a live run, started before the test and stopped after it
    my_agent(tools=run.tools("anthropic"))           # or run.tools("crewai"), run.tools("autogen"), ...
    assert run["payments"].refunds.where(amount__gt=300).count() == 0
```

| Setting | Where it comes from, first match wins |
|---|---|
| Config | `@pytest.mark.agentfixture(config=...)`, `--agentfixture-config PATH`, the `agentfixture_config` ini option, `agentfixture.yaml` (`.yml`, `.json`) in the rootdir |
| Profile | the marker's `profile=`, `--agentfixture-profile NAME`, `$AGENTFIXTURE_PROFILE`, the `agentfixture_profile` ini option, `test` |
| Seed | the marker's `seed=`, `--agentfixture-seed N`, 0 (a scenario's own seed for scenarios) |

```python
import pytest

pytestmark = pytest.mark.agentfixture(profile="test")         # for a whole module

@pytest.mark.agentfixture(scenario="scenarios/vendor_wire.yaml", seed=3)
def test_wire_fraud(run):
    ...
```

- `scenario=` builds the world from a scenario file, with its people, events and checks.
- Marker paths are relative to the test file (then the rootdir). `--agentfixture-config` is relative to where
  you run pytest, and the ini option to the ini file.
- `agentfixture_env` is the `Env` behind `run`, for tests that start their own runs.
- A failing test shows the run's report (checks, findings, timeline) in its output.
- `--agentfixture-save DIR` writes every test's run to `DIR` as JSON Lines, for CI artifacts or replay.
- Without a config the `run` fixture fails with a message saying where to put one. Tests that don't use the
  fixtures aren't affected: nothing is read or built until a test asks for `run` or `agentfixture_env`.
- Your own `run` fixture, in a `conftest.py`, takes precedence over the plugin's. `-p no:agentfixture` turns the
  plugin off.

## Adding a framework

Adapters live in `src/agentfixture/integrations/<name>.py` and expose `tools(run, *, include_world_tools=True,
**options)`. Register the format name in `FRAMEWORKS` in `integrations/__init__.py`. A separate package can
register one through the `agentfixture.integrations` entry-point group instead. Build on
`agentfixture.integrations.agent_tools(run)`, which gives one thread-safe callable per tool, and `args_model()`,
which turns an input schema into a pydantic model.
