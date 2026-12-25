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
