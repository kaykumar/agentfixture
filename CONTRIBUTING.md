# Contributing to agentfixture

Thanks for helping. The most useful thing you can add is a **component**: a virtual version of a service
that agents use, such as Robinhood, Salesforce, Jira, Shopify, Zendesk, an airline, or a hospital EHR. Where a
good emulator already exists, an **adapter** that wraps it is the other way in.

Looking for something to pick up? Try an issue labelled
[good first issue](https://github.com/kaykumar/agentfixture/labels/good%20first%20issue) or
[help wanted](https://github.com/kaykumar/agentfixture/labels/help%20wanted), and comment on it so others know you're on it.
Please follow the [code of conduct](CODE_OF_CONDUCT.md), and report security problems privately ([SECURITY.md](SECURITY.md)).

## Add a component

You don't need to change this repo. Components are separate Python packages that agentfixture finds
through the `agentfixture.components` entry point.

```bash
pip install agentfixture
agentfixture new component robinhood
cd agentfixture-robinhood
pip install -e '.[dev]'
pytest
```

Then:

1. **Model the resources** (orders, positions, tickets, ...) as `Resource` subclasses. Use `Decimal` for money.
2. **Write the tools** as methods decorated with `@tool`. Each tool takes `self` and `s: State`, and then typed
   arguments. Write a docstring, because the model reads it to decide what to call.
   - Mark tools that change anything with `mutating=True`, and tools that move money or data with `risk="money"` or `risk="data"`.
   - Raise `ToolError("code", "message")` for anything the real service would reject.
     Agents learn the most from realistic failures like over a limit, not found or insufficient funds.
   - Call `s.emit("yourservice.something", ...)` when people might react to what happened.
3. **Match the real service.** Use the same tool names, argument names and error codes as the vendor's API or
   MCP server where you can. That way an agent tested on your component behaves the same way on the real thing.
4. **Pass conformance.** `agentfixture.testkit.conformance(YourComponent())` must pass. Add `examples`
   so it exercises your mutating tools.
5. **Publish it** as `agentfixture-<name>` on PyPI, then open a PR adding it to the community list in the README.

Never put real credentials, real customer data, or calls to the real service in a component. The conformance
kit runs your component with outbound network blocked.

If an engine for the domain already exists (chat, CRM, payments...), a **flavour** is less work than a new
component: `agentfixture new flavour hubspot --engine crm --from-mcp hubspot.tools.json` copies the vendor's
tools, guesses the mapping onto the engine and leaves a `VendorShape` for the vendor's ids, results and errors.
See [docs/FLAVOURS.md](docs/FLAVOURS.md).

## Add an adapter

An adapter wraps an emulator that already exists (a Docker image or a local program), so each run gets its own
copy with tools, snapshots, checks and a recording proxy. Like components, adapters are best published as separate
packages, found through the same `agentfixture.components` entry point:

```bash
agentfixture new adapter wiremock --image wiremock/wiremock:3.9.1 --port 8080 --ready-path /__admin/health
cd agentfixture-wiremock
pip install -e '.[dev]'
pytest                       # no Docker needed: a fake docker CLI and a stand-in server; the real-Docker test skips
```

The generated adapter is built on `agentfixture.adapters.sdk.Adapter`, which starts and stops the emulator, hands
agent code its address through `run.environ()`, records what agent code sends it, keeps the final state and takes
snapshots. You replace the generic tools with the emulator's real operations, say what its state is
(`read_state()`) and make the stand-in answer like the real thing. The guide, with a worked example and a
checklist, is [docs/WRITING_ADAPTERS.md](docs/WRITING_ADAPTERS.md).

Adapters for widely used emulators can also come to this repo: open an issue first. They go in
`src/agentfixture/adapters/`, keep the core's only dependency as pydantic (anything else behind an extra), and need
unit tests that run without Docker plus a real-Docker test in `tests/integration/` (CI runs it).

## Work on the core

```bash
git clone https://github.com/kaykumar/agentfixture
cd agentfixture
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```

- `src/agentfixture/spec.py` is the component contract, and it changes rarely and carefully.
- `src/agentfixture/sdk/` is the component SDK.
- `src/agentfixture/env.py`, `humans.py`, `guard.py` and `report.py` are the runtime.
- `src/agentfixture/components/` holds the built-in components.
- `src/agentfixture/adapters/` holds the adapters; `adapters/sdk.py` is the adapter SDK.

Keep the core's only dependency as pydantic. Optional features go behind extras (for example `agentfixture[mcp]`).
Please add tests with every change. `pytest` should pass on Python 3.10 and later, and
`pytest --cov=agentfixture` must stay at or above 90% coverage (unit and integration tests together;
CI fails below that).

## Design

Larger changes should start with an issue. The design notes in [docs/DESIGN.md](docs/DESIGN.md) and
[docs/CODE_STRUCTURE.md](docs/CODE_STRUCTURE.md) describe where the project is heading.
