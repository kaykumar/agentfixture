# Profiles: one config, virtual, sandbox or real

Your agent's code never changes between an eval and production. Only the profile does.

```python
from agentfixture import Env

env = Env.from_config("agentfixture.yaml")            # profile: $AGENTFIXTURE_PROFILE, else "test"
env = Env.from_config("agentfixture.yaml", profile="staging")

with env.run() as run:
    tools = run.tools()          # same tool names in every profile
    ...
    print(run.report())          # the report says which mode each component ran in
```

`Env.from_config` takes a `.yaml`/`.yml` file (needs `pip install "agentfixture[yaml]"`), a `.json`
file, or a plain dict, so it works without PyYAML too. A full example is in
[`examples/agentfixture.yaml`](../examples/agentfixture.yaml).

## Modes

Each component runs in one of three modes, chosen per profile:

| Mode | What the agent talks to | Built from |
|---|---|---|
| `sim` | The virtual component (stateful, offline, resettable) | `component:` and `options:` |
| `sandbox` | The vendor's test environment, through its own MCP server | the `sandbox:` section (or `remote:`) |
| `real` | The vendor's production MCP server | the `real:` section (or `remote:`) |

Components from the registry can also report `emulator` (a local emulator wrapped as a component);
in a config file that's still `sim` mode.

## The file

```yaml
name: support                         # optional; defaults to the file name

components:
  teams: teams                        # shorthand: name -> installed component, default options
  email:
    component: email                  # an installed component (see `agentfixture components`)
    options: {address: support@acme.test}    # constructor arguments
  payments:
    component: payments
    options: {charges: [{id: ch_77, customer: cus_1, amount: "900.00"}]}
    sandbox:                          # how to reach the vendor's MCP server in sandbox mode
      command: [npx, -y, "@your-vendor/payments-mcp"]     # stdio server (a list, or a string split like a shell)
      env: {PAYMENTS_API_KEY: "${PAYMENTS_TEST_KEY}"}    # only these variables reach the server
    real:
      command: [npx, -y, "@your-vendor/payments-mcp"]
      env: {PAYMENTS_API_KEY: "${PAYMENTS_LIVE_KEY}"}
      tools: {create_refund: {mutating: true, risk: money}}
  crm:
    component: mycompany.components:CRM    # or "module:attribute" for a component that isn't installed
    remote:                           # one server for both sandbox and real
      url: https://crm.example.test/mcp     # streamable HTTP
      headers: {Authorization: "Bearer ${CRM_TOKEN}"}

egress: [api.anthropic.com]           # settings for every profile; each profile may override them
credentials: error
policy: {}
tick: 2                               # simulated seconds per agent tool call

profiles:
  test:
    default: sim                      # the mode for components the profile doesn't name
  staging:
    default: sandbox
    teams: sim                        # per-component override
    email: sim
  prod:
    default: real
    teams: sim
    email: sim
    policy:
      require_approval: [{risk: money, over: 100, approver: console}]
```

**`components`**: each key is the component's name (tools are exposed as `<name>_<tool>`). The value
is either a string (the component to use) or a mapping with:

- `component`: an installed component (`teams`, `payments`, `sql`...) or `module:attribute`. Defaults to the key.
- `options`: keyword arguments for its constructor (`name` is set to the key).
- `record`: `false` turns off the recording proxy of an adapter that starts an emulator (Postgres, Mailpit,
  Backlot, AWS, Google Cloud, Azure), so agent code reaches the emulator directly and its calls aren't logged.
  On by default; see [Recording direct calls](ADAPTERS.md#recording-direct-calls).
- `sandbox`, `real`, `remote`: where the vendor's MCP server is. `remote` is used for whichever of
  sandbox or real has no section of its own. Keys: `command` *or* `url`, plus `env`, `headers`,
  `cwd` (relative to the config file), `tools` (metadata overrides), `hide` (tool names or globs to
  leave out), `timeout` (seconds, default 60), `strip_prefix` and `rename` (see
  [Matching tool names](#matching-tool-names)) and, in `sandbox`/`remote` only, `reset` (see
  [Clean state between trials](#clean-state-between-trials)).

A component with only `remote:` has no virtual version, so it can't run in `sim` mode.

**`profiles`**: each profile has `default` (mode for unnamed components, default `sim`), any number of
`<component>: <mode>` overrides, and optionally `egress`, `credentials`, `policy` and `tick`, which
replace the top-level settings for that profile. Without a `profiles:` section there is one profile,
`test`, with everything in `sim`. If a profile puts a component in `sandbox` or `real` and the
component has no section for it, loading fails with a message saying so. It never falls back to `sim`
silently, because the report would then claim a mode that didn't run.

Component names can't be `default`, `egress`, `credentials`, `policy` or `tick`, since those are profile keys.

**`egress`**: a list (or one string) of allowed host globs turns on the egress guard (`deny_egress`);
`true` blocks everything; absent or `false` leaves it off. Hosts of `url:` remotes in sandbox/real
mode are added to the allow-list automatically. stdio servers run in their own process, which the
in-process guard doesn't cover.

**`credentials`**: `error`, `warn` (default) or `off`, or `{mode: error, allow: [VAR, ...]}`.

**`humans`** aren't supported in the file yet. Use `profiles.builder_from_config(path, profile)`,
which returns the `EnvBuilder`, and add people with `.with_humans(...)` before `.build()`.

## Credentials and the tripwire

- `${VAR}` and `${VAR:-default}` in `command`, `url`, `env` and `headers` are expanded from your
  environment when the run starts. Nothing is read for components the profile runs in `sim`, so the
  test profile needs no keys. A missing variable stops the run with an error that names it (never a value).
- The server process gets a minimal environment (`PATH`, `HOME`, `USER`...) plus its `env:`. The rest
  of your shell, including other keys, is not passed on.
- The production-credential tripwire still runs in every profile. In `sim` it works as before: a
  `sk_live_...` anywhere in the environment warns or stops the run. In `sandbox` and `real`, the
  variables that a component itself references (`PAYMENTS_LIVE_KEY` above) are allowed past the
  tripwire, because those keys are supposed to be there. Every other variable is still checked. So a
  live key for a component the profile runs in `sim` mode still trips it. This is what keeps a
  mis-set profile from quietly mixing production keys into an eval.
- For an `Env` built in code, pass `Remote(...).credential_vars` to `.credentials(allow=...)` yourself.

## Remote components

`sandbox` and `real` components are `agentfixture.remote.Remote` proxies. You can use them directly:

```python
from agentfixture.remote import Remote

payments = Remote("payments", command=["npx", "-y", "@your-vendor/payments-mcp"],
                  env={"PAYMENTS_API_KEY": "${PAYMENTS_TEST_KEY}"}, mode="sandbox")
env = Env.builder("staging").with_(payments).credentials(allow=payments.credential_vars).build()
```

- When the run starts, the proxy starts the server (stdio) or connects to it (streamable HTTP), lists
  its tools and offers them unchanged: names, descriptions and input schemas are the server's own.
  The agent sees `payments_<tool>`, the same as with the virtual component when its tool names match.
- Each call is forwarded and written to the action log like any other. An error result becomes a
  `ToolError`: an `{"error": code, "message": ...}` result keeps its code, and anything else is
  `remote_error`. A broken connection or timeout is `remote_unavailable`.
- **Tool metadata** (used by policies): a `tools:` override wins; then the virtual component's tool
  of the same name (so `create_refund` keeps `risk: money`); then MCP annotations. A tool is mutating
  unless it's annotated `readOnlyHint: true`, and has risk `destructive` if annotated `destructiveHint: true`.
- The MCP client runs on a background thread, so the run's API stays synchronous. `run.stop()` closes
  the session and the server process. Both mcp 1.x and 2.x work.
- **Snapshots:** the state lives on the vendor's side, so `snapshot()` does nothing and `restore()`
  can't undo anything by itself. See [Clean state between trials](#clean-state-between-trials).
  `run["payments"]` has no tables for a remote component; check outcomes through the action log
  (`run.actions`) instead.

## Matching tool names

The point of profiles is that the agent sees the same tools in every profile. The run names a tool
`<component>_<tool>`, so the remote server's tool names have to match the virtual component's:

- **The server prefixes its tools** (`slack_post_message`): `strip_prefix: slack_` exposes it as
  `post_message`, so a component called `slack` shows `slack_post_message`, not `slack_slack_post_message`.
- **Names differ in other ways**: `rename: {chat_postMessage: post_message}` maps one server tool to
  one exposed name. `rename` wins over `strip_prefix`. Two server tools that would end up with the same
  name stop the run with an error.
- `tools:` overrides and `hide:` patterns match either the server's name or the exposed name.
- **The virtual side** should copy the vendor's tools: that's what flavours are for. Capture the real
  server once, build the virtual component as a flavour of that schema, and check them in CI:

```bash
agentfixture capture --command "<command that starts the vendor's server>" -o slack.tools.json
agentfixture parity agentfixture.flavours.slack:slack_compatible --against slack.tools.json --exposed
```

See [FLAVOURS.md](FLAVOURS.md) for the Slack, Teams and Salesforce flavours.

## Clean state between trials

agentfixture can't undo changes on a vendor's service. For a sandbox you can describe the cleanup
yourself with `reset`, which runs on `run.reset()`:

```yaml
crm:
  component: agentfixture.flavours.salesforce:salesforce_compatible
  sandbox:
    url: https://sandbox.example.test/mcp
    headers: {Authorization: "Bearer ${SF_SANDBOX_TOKEN}"}
    reset: mycompany.evals:clean_sandbox     # a function that gets the component
    # or fixed tool calls, using the exposed names:
    # reset: [{tool: delete_record, args: {objectName: Case, recordId: "500xx000001"}}]
```

```python
# mycompany/evals.py
def clean_sandbox(crm):
    found = crm.call("query", {"query": "SELECT Id FROM Case WHERE Subject LIKE 'eval-%'"}, actor="system")
    for row in found["records"]:
        crm.call("delete_record", {"objectName": "Case", "recordId": row["Id"]}, actor="system")
```

- The cleanup calls run as actor `system` and, with `state_reset`, start the new trial's log.
- If the hook fails, or there isn't one, the run carries on with a `RemoteStateWarning` and logs
  `state_not_restored`.
- **Reset hooks never run in `real` mode.** A `real:` section with `reset` is refused, and a shared
  `remote:` section's `reset` is ignored when the profile runs it in `real` mode. Cleanup code must
  never be one typo away from deleting production data.
- Without a hook, use a fresh sandbox account per trial if trials need clean state.

## Policy (guarded real mode)

A policy is checked before every tool call the agent makes, in every mode:

```python
from agentfixture.policy import Policy

policy = (Policy()
    .read_only("crm")                                         # block every mutating CRM tool
    .require_approval(risk="money", over=100, approver=ask)   # approval for money moves over 100
    .rate_limit("teams_post_message", per_minute=5)
    .deny("bank_*"))

env = Env.builder("support").with_(...).policy(policy).build()
```

In a config file:

```yaml
policy:
  read_only: [crm]
  deny: ["bank_*"]
  require_approval:
    - {risk: money, over: 100, approver: console}
    - {tools: ["crm_delete_*"], approver: "mycompany.approvals:ask_oncall"}
  rate_limit:
    - {tool: teams_post_message, per_minute: 5}
    - {tools: ["crm_*"], per_hour: 100, clock: wall}
```

- **Blocked calls** raise `ToolError("blocked_by_policy", reason)`, so the agent gets an error result
  it can react to. They're written to the action log with actor `policy`, added to `run.findings`
  (`kind: policy_blocked`) and listed in the report. Approvals are logged as `policy.approved`.
  A blocked call doesn't fail `report.passed` by itself; add a check if it should.
- **Tool patterns** are globs on the name the agent sees (`bank_*`, `teams_post_message`);
  `teams.post_message` also works.
- **`read_only(*components)`** blocks tools with `mutating` set. Reads still work.
- **`require_approval(risk=None, over=None, approver=None, *, tools=(), components=(), amount_args=None)`**:
  matches tools with that `risk` and/or in `tools`/`components`; with none of them, every mutating tool.
  With `over`, only calls moving more than that need approval.
  - **Amounts** come from the first present argument among `amount`, `amount_usd`, `total` (as is)
    and `amount_cents`, `amount_in_cents`, `amount_minor` (divided by 100). If your vendor's `amount`
    is in cents, pass `amount_args={"amount": 0.01}`. If a call has no amount argument, it needs approval.
  - **Approvers:** a callable `fn(request) -> True | False | "reason"` (gets an `ApprovalRequest` with
    the tool, arguments, amount, risk, mode and the run); a simulated person's handle, whose behaviour
    needs an `approve(request)` method; `"console"`, which asks on the terminal (`/dev/tty`, so it
    also works under `agentfixture mcp`; with no terminal the call is blocked); or `None`/`"deny"`
    (default), which blocks. In config, `module:function` names a callable and `human:<handle>` a person.
  - Approval is synchronous: no simulated time passes while an approver decides.
- **`rate_limit(*tools, per_minute=|per_hour=, clock="auto")`** counts the agent's calls that passed
  the policy, in a sliding window, across all matching tools. `auto` uses simulated time for virtual
  components and wall-clock time for sandbox and real ones (simulated time only moves about 2 seconds
  per call, which means nothing to a real API's limits). `sim` and `wall` force one or the other.
- Only the agent's calls (`run.call`/`run.handle`) are checked; simulated people act freely.
- Rules are checked in this order: deny, read-only, rate limit, approval.

## Telling an agent how to connect: `run.mcp_servers()`

```python
servers = run.mcp_servers()
# [{"name": "agentfixture", "mode": "sim", "components": ["teams", "email"], "type": "stdio",
#   "command": "/path/to/python", "args": ["-m", "agentfixture.cli", "mcp", "--config", "...",
#   "--profile", "staging", "--only", "teams,email", "--seed", "0"]},
#  {"name": "payments", "mode": "sandbox", "components": ["payments"], "type": "stdio",
#   "command": "npx", "args": ["-y", "@your-vendor/payments-mcp"], "env": {"PAYMENTS_API_KEY": "..."}}]

from agentfixture.profiles import mcp_config
options = ClaudeAgentOptions(mcp_servers=mcp_config(servers))   # {"payments": {"type": "stdio", ...}, ...}
```

- Sandbox and real components point straight at their own MCP server, with `${VAR}` expanded. The
  result can contain secrets, so don't write it to disk.
- Virtual components share one entry that starts `agentfixture mcp` in a new process: with `--config`
  and `--profile` if the env came from a file, else pass `run.mcp_servers(target="module:attr")`.
  That process has **its own run** (same seed, its own log and report: add `--report run.jsonl` to
  its args to keep it). To have the agent's calls land in this run's log, give the agent
  `run.tools()` and `run.handle()` instead.
- **Proxying is the default when it matters.** If the env has a policy, a component in `real` mode, or
  a remote with `strip_prefix`/`rename`, every component is routed through one `agentfixture mcp`
  server that applies the policy, keeps the action log and shows the same tool names as the virtual
  components. Otherwise sandbox servers are listed directly. `proxy=True` always proxies;
  `proxy=False` always connects directly, with a warning when that loses the policy, the log or the names.

## CLI

```bash
agentfixture profiles agentfixture.yaml                 # each profile's modes, egress, credentials, policy
agentfixture mcp --config agentfixture.yaml --profile test             # serve the env over MCP (stdio)
agentfixture mcp --config agentfixture.yaml --only teams,email --report run.jsonl
agentfixture isolate --config agentfixture.yaml --image python:3.12-slim -v .:/app:ro -w /app -- python agent.py
```

`agentfixture isolate` runs your agent's own process in a Docker container whose only way out is the run
(see [ISOLATION.md](ISOLATION.md)).

`agentfixture profiles` doesn't start or contact anything, and doesn't need any keys.

## Limitations

- No snapshot or restore for sandbox and real components; use a sandbox `reset` hook (see above).
- The egress guard covers the Python process only. A stdio MCP server runs in its own process and can
  reach any host, so the run warns when the guard is on and such a server is configured. Use a `url:`
  server, or run the server in a container with its own network rules. For the agent's own process,
  `run.isolated()` / `agentfixture isolate` does that (see [ISOLATION.md](ISOLATION.md)).
- agentfixture in front of production is a guarded pass-through: it adds a hop and has no high
  availability of its own. Use real mode for supervised runs and canaries, with a strict policy.
- `run["component"]` state queries only work for virtual components.
- Streamable HTTP remotes are tested with an in-memory stand-in for the network. stdio remotes are
  tested end to end against a real MCP server in a subprocess. No test contacts a vendor.
- The `emulator` mode belongs to adapter components; a profile can't switch a component to it.
- `humans:` can't be set in the config file yet.
