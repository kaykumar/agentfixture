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

<!-- llamaindex -->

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

<!-- crewai -->

## More frameworks

<!-- more -->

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

## pytest

<!-- pytest -->

## Adding a framework

Adapters live in `src/agentfixture/integrations/<name>.py` and expose `tools(run, *, include_world_tools=True,
**options)`. Register the format name in `FRAMEWORKS` in `integrations/__init__.py`. A separate package can
register one through the `agentfixture.integrations` entry-point group instead. Build on
`agentfixture.integrations.agent_tools(run)`, which gives one thread-safe callable per tool, and `args_model()`,
which turns an input schema into a pydantic model.
