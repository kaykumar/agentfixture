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

## Claude Agent SDK

<!-- claude-agent-sdk -->

## OpenAI Agents SDK

<!-- openai-agents -->

## LangChain and LangGraph

<!-- langchain -->

## LlamaIndex

<!-- llamaindex -->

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

<!-- more -->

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
