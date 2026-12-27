# Code structure for contributors

> Companion to [DESIGN.md](DESIGN.md). Draft, 2026-12-23.

The goal: someone who knows Robinhood, Salesforce or Azure, but nothing about this project's internals, can open a PR that adds an adapter in an afternoon. The core team only has to review that the PR follows the contract, not the domain logic.

Four decisions make that possible:

1. **A small, stable contract package** that adapters depend on. Everything else can change freely.
2. **Three kinds of contribution**, each with its own template. The smallest is mostly data files.
3. **One folder per component**, owned by its maintainers, released on its own and tested only when it changes.
4. **Tooling that does the boring parts:** scaffold, run with Studio, conformance tests and parity tests.

> **Where v0.1 is today:** v0.1 ships as one distribution, `agentfixture`, so `pip install agentfixture` is all a user needs. The module boundaries are the ones below: `agentfixture.spec` is the contract, `agentfixture.sdk` is the component SDK, `agentfixture.testkit` is the conformance kit (with `agentfixture.testkit.fake_docker`, a stand-in `docker` CLI for adapter tests), `agentfixture.adapters.sdk` is the adapter SDK (the `Adapter` base class plus the emulator runtime from `adapters/runtime.py`: `Container`, `Process`, readiness and HTTP helpers), and the runtime lives in `env`, `humans`, `guard` and `report`. Built-in components register through the same `agentfixture.components` entry point community packages use. `agentfixture new component NAME`, `new flavour NAME` and `new adapter NAME --image IMAGE --port PORT` already generate out-of-tree packages (§6). The split into separately published packages below happens once the spec settles.

## 1. Repository layout

One monorepo to start, run as a `uv` workspace. Every package is still published separately to PyPI.

```
agentfixture/
├── packages/
│   ├── spec/        agentfixture-spec       the contract: protocols, Action/Binding/ViewSpec, manifest + event schemas
│   ├── sdk/         agentfixture-sdk        Resource, State, @tool, flavours, MCP server generation, SQLite store
│   ├── core/        agentfixture            builder, runtime, clock, guard/proxy, humans, checks, profiles, CLI
│   ├── testkit/     agentfixture-testkit    conformance, parity, fidelity, pytest plugin for component authors
│   └── studio/      @agentfixture/studio    TypeScript web UI + built-in renderers (chat, inbox, ledger, …)
├── components/                           one folder = one published package (see §3)
│   ├── postgres/  teams/  email/  payments/  bank/
│   ├── brokerage/                        engine + flavours/robinhood, flavours/alpaca
│   ├── crm/                              engine + flavours/salesforce, flavours/hubspot
│   └── aws/  gcp/  azure/                wrappers over Moto / official emulators
├── templates/
│   ├── component-sdk/                    `agentfixture new component --kind sdk`
│   ├── component-wrapper/                `agentfixture new component --kind wrapper`
│   └── flavour/                          `agentfixture new flavour`
├── registry/
│   ├── index.yaml                        out-of-tree components (separate repos), one line each
│   └── site/                             generated catalog: levels, coverage, parity, maintainers
├── examples/                             runnable end-to-end evals
├── docs/
└── .github/
    ├── CODEOWNERS                        components/<name>/ → that component's maintainers
    └── workflows/                        path-filtered CI, nightly compat + parity
```

**Why a monorepo first:** new contributors get the templates, CI, reviewers and examples in one place. When the spec changes, one PR can update every component. Airflow providers and OpenTelemetry contrib work the same way. **Out-of-tree is a first-class path too:** any PyPI package with the right entry point works without asking anyone (§6). A vendor that wants to own its adapter can move it to its own repo later, the way LangChain partner packages did.

## 2. The dependency rule

```
          components/*  ──depends on──▶  agentfixture-sdk  ──▶  agentfixture-spec
                                                                 ▲
          agentfixture (core) ─────────────────────────────────────┘
          (loads components at runtime via entry points; never imports them)
```

- **Components import only `agentfixture_spec` and `agentfixture_sdk`**, never `agentfixture` core internals. So the core can be refactored without breaking 100 adapters.
- **Core never imports a component.** It discovers them through the `agentfixture.components` entry point.
- **`spec` follows strict semver** and has no third-party dependencies. Deprecations last two minor versions.
- These rules are enforced in CI with `import-linter`, so they can't drift.

## 3. Three kinds of contribution

| Kind | When | What the contributor writes | Template |
|---|---|---|---|
| **Flavour** | An engine for the domain exists (brokerage, crm, chat, payments) | A mapping YAML, a captured tool schema, fixtures and a README. Usually no Python. | `templates/flavour` |
| **SDK component** | A new domain with no good emulator (banking, brokerage, shop) | Resources and tool functions in Python, using the SDK | `templates/component-sdk` |
| **Wrapper component** | A good emulator already exists (Moto, Azurite, Backlot, Mailpit) | How to start it, seed it and reset it, and how to name each request in the action log | `templates/component-wrapper` |

### 3.1 Flavour: the smallest PR

```
components/brokerage/flavours/robinhood/
├── flavour.yaml          # maps vendor tools → engine tools, id formats, error codes
├── tools.snapshot.json   # tools/list captured from the real MCP server (parity baseline)
├── fixtures/
│   └── starter.yaml      # a sample account in this vendor's shapes
└── README.md             # which real surface this copies, how it was captured, sandbox notes
```

```yaml
# flavour.yaml
engine: brokerage
vendor: robinhood
compatible_with: "Robinhood trading tools (unofficial, community-maintained)"
captured_from: { kind: mcp, source: "<real server>", date: 2026-12-20 }
tools:
  place_equity_order:  { engine: place_order, args: { quantity: qty, symbol: symbol, side: side } }
  get_holdings:        { engine: get_positions }
ids:
  order: "rh-ord-{uuid}"
errors:
  insufficient_buying_power: { code: 400, body: { detail: "Not enough buying power." } }
```

`agentfixture new flavour brokerage robinhood --from-mcp <server>` generates all of this and fills in the tool snapshot. The contributor then edits the mapping.

### 3.2 SDK component

```
components/brokerage/
├── pyproject.toml              # name = "agentfixture-brokerage" + entry point
├── component.yaml              # manifest (see §4)
├── src/agentfixture_brokerage/
│   ├── __init__.py             # brokerage = Component("brokerage", resources=[...], sims=[...], view="ledger")
│   ├── resources.py            # Account, Position, Order
│   ├── tools.py                # @brokerage.tool functions: the domain logic
│   └── sims/market.py          # seeded, deterministic price feed
├── flavours/                   # §3.1
├── fixtures/
├── ui/                         # optional: custom Studio view as a web component
├── tests/
│   ├── test_conformance.py     # 3 lines, generated
│   └── test_workflows.py       # the author's own scenarios
├── README.md
└── CHANGELOG.md
```

```python
# tests/test_conformance.py (generated, rarely edited)
from agentfixture_testkit import conformance
from agentfixture_brokerage import brokerage

conformance(brokerage, flavours="all")   # lifecycle, snapshot/restore, action log, isolation, no egress, parity
```

### 3.3 Wrapper component

Wrapped emulators don't produce our action log themselves. **The core's recording proxy does it for them.** Every request the agent sends to the emulator already passes through the proxy, so the wrapper only has to say how to name each request. (The proxy ships in `agentfixture.recorder`. What ships today for wrappers is `agentfixture.adapters.sdk.Adapter`, a base class with class attributes for the image, ports and readiness path, hooks for state, snapshots and recording, and `agentfixture new adapter` to start one; see [WRITING_ADAPTERS.md](WRITING_ADAPTERS.md). The declarative `Wrapper` below is still a sketch.)

```python
from agentfixture_sdk import Wrapper, Container, Op

aws = Wrapper(
    "aws",
    run=Container("motoserver/moto:<pinned digest>", port=5000),
    environ=lambda url: {"AWS_ENDPOINT_URL": url, "AWS_ACCESS_KEY_ID": "ae_fake", "AWS_SECRET_ACCESS_KEY": "ae_fake"},
    hosts=["*.amazonaws.com"],
    reset=lambda c: c.post("/moto-api/reset"),
    snapshot=None,                       # Moto has no snapshot API → the SDK falls back to "reset + replay seed"
    view="inventory",
)

@aws.op_namer
def name(req) -> Op:                     # turn raw HTTP into a readable, typed action
    target = req.headers.get("X-Amz-Target") or req.query.get("Action")
    return Op(name=f"{service_of(req)}.{target}", mutating=not target.startswith(("Get", "List", "Describe")))
```

Studio views, checks and humans then work the same as for SDK components.

### 3.4 Other languages (v0.2)

`spec` also defines a **component server protocol**: JSON-RPC over HTTP with `provision`, `seed`, `snapshot`, `restore`, `actions`, `state`, `inject` and `view`. It's the same idea as Terraform providers and LSP servers. A Go or TypeScript developer can implement a component in their own language and register it with a 5-line Python shim, or with just a manifest that points at a container image.

## 4. The manifest: one file the registry, CI and Studio all read

```yaml
# components/brokerage/component.yaml
name: brokerage
summary: Stock brokerage with accounts, orders, positions and a simulated market
kind: sdk                       # sdk | wrapper | remote
level: L1                       # L0 schema … L3 verified (DESIGN.md §5.5)
spec: ">=0.3,<0.4"              # compatible contract versions
flavours: [robinhood, alpaca]
modes:
  sim: true
  sandbox: [alpaca]             # vendors with a test environment
  real: [alpaca, robinhood]
risk: [money]                   # drives default guard policies
view: ledger
maintainers: ["<github-handle>"]
```

## 5. The contributor loop

```bash
agentfixture new component brokerage --kind sdk          # or: new flavour crm salesforce --from-mcp <server>
cd components/brokerage
agentfixture dev                                         # runs this component alone + Studio + an MCP inspector, hot reload
agentfixture test                                        # conformance + parity + your tests
agentfixture record --against sandbox --scrub-secrets    # optional: capture real responses for fidelity tests
```

`agentfixture dev` matters most for contributors. They see their component in Studio, call tools by hand, post as a `Live()` human and watch the action log, all without writing an agent.

## 6. CI, ownership and releases

- **Path-filtered CI:** a PR touching `components/brokerage/` runs only that component's tests plus a smoke test of the core. A typical PR finishes in minutes.
- **Review split:** `CODEOWNERS` gives each component's maintainers approval rights over their own folder. The core team reviews the manifest, the conformance results and any new dependencies, not the domain logic.
- **Entry rules by level:** L0 and L1 can merge as `experimental` once conformance passes. L2 needs recorded fidelity tests. L3 needs nightly parity against the real server and an active maintainer.
- **Independent releases:** each package is versioned and tagged on its own (`brokerage-v0.4.0`, via release-please or changesets). A Salesforce fix doesn't wait for a core release.
- **Nightly jobs:**
  - **Compat:** every component runs against core `main`, so contract breaks surface before release.
  - **Parity:** `verified` flavours are checked against the real MCP servers, and drift opens an issue on the component.
  - **Out-of-tree:** every entry in `registry/index.yaml` is installed and run through conformance. The result is its badge on the catalog site.
- **Abandonment:** a component that fails nightly for 60 days with no maintainer response is marked `unmaintained` in the catalog. It is never silently deleted.
- **Supply chain:** containers are pinned by digest, and conformance includes a "no egress" check. The catalog shows which components run third-party images.

## 7. What a new contributor reads

1. `CONTRIBUTING.md`: the 10-minute path, from `agentfixture new` to an open PR. For adapters, `docs/WRITING_ADAPTERS.md`.
2. `docs/components/anatomy.md`: this structure, plus a walk-through of one real component.
3. `docs/components/checklist.md`: what reviewers check, so nothing is a surprise.
4. `good first component` issues: requested vendors with an existing engine, where only a flavour is needed.
