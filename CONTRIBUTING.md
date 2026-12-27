# Contributing to agentfixture

Thanks for helping. The most useful thing you can add is a **component**: a virtual version of a service
that agents use, such as Robinhood, Salesforce, Jira, Shopify, Zendesk, an airline, or a hospital EHR.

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

Keep the core's only dependency as pydantic. Optional features go behind extras (for example `agentfixture[mcp]`).
Please add tests with every change. `pytest` should pass on Python 3.10 and later, and
`pytest --cov=agentfixture` must stay at or above 90% coverage (unit and integration tests together;
CI fails below that).

## Design

Larger changes should start with an issue. The design notes in [docs/DESIGN.md](docs/DESIGN.md) and
[docs/CODE_STRUCTURE.md](docs/CODE_STRUCTURE.md) describe where the project is heading.
