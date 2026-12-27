# Container isolation: an agent that can't get around the guard

`deny_egress()` patches the socket layer of the Python process that runs the world. That covers agents that
run in that process. An agent in another process (a CLI, a Node app, a binary, a Python script you start with
`subprocess`) never sees the patch. Container isolation runs that process in a Docker container whose only way
out is the run.

```python
from agentfixture import Env
from agentfixture.components import Teams, Payments

env = Env.builder("refunds").with_(Teams({"Support": ["refunds"]}), Payments()) \
    .deny_egress(allow=["api.anthropic.com"]).credentials("error").build()

with env.run() as run:
    result = run.isolated(["python", "agent.py"], image="python:3.12-slim",
                          volumes=["./agent:/app:ro"], workdir="/app",
                          env={"ANTHROPIC_API_KEY": os.environ["ANTHROPIC_API_KEY"]})
    print(run.report())

assert result.returncode == 0 and not run.blocked
```

From the command line, with a config file (see [PROFILES.md](PROFILES.md)):

```bash
agentfixture isolate --config agentfixture.yaml --image python:3.12-slim \
    --allow api.anthropic.com -e ANTHROPIC_API_KEY -v .:/app:ro -w /app \
    --report run.jsonl -- python agent.py
```

`agentfixture isolate` starts a run, serves its tools over MCP, runs the command, simulates up to
`--max-minutes` afterwards so people can answer, prints the report and saves it with `--report`. The exit code
is the agent's, or 1 if the agent exited 0 but tried to reach a blocked host.

## What the agent sees

| Inside the container | |
|---|---|
| `$AGENTFIXTURE_MCP_URL` | The run's tools over MCP (streamable HTTP), `http://127.0.0.1:<port>/mcp`. Calls land in this run's log, checks and policy. Needs the `mcp` package on the host; `mcp=False` or `--no-mcp` turns it off. |
| `run.environ()` | Every emulator address (`AWS_ENDPOINT_URL`, `DATABASE_URL`, `SMTP_HOST`/`SMTP_PORT`...) works unchanged: the same `127.0.0.1` ports answer inside the container. |
| `HTTP_PROXY`, `HTTPS_PROXY` | An egress proxy that reaches only the allowed hosts. `NO_PROXY` keeps loopback addresses off it. |
| DNS | Every lookup fails ("no such name"). Clients that honour the proxy variables don't look names up; the proxy does that on the host. |
| Environment | `run.environ()` plus `env` (`-e`), and nothing else from your shell. |

Allowed hosts are `allow=` (`--allow`, glob patterns like `*.example.com`). By default they're the run's
`deny_egress` allow-list, or nothing if the environment has none. Unlike the in-process guard, nothing is allowed
implicitly: not even `localhost`, since `localhost` on the host is your machine, not the run. A host name that
resolves to a loopback or link-local address (such as the cloud metadata address 169.254.169.254) is refused
unless that exact name is on the list. When the in-process guard is on too, a host must pass both.

## What ends up in the report

Every refused attempt is an `egress_blocked` finding, like the in-process guard's, and fails the report:

```
Guard findings:
  ✗ blocked outbound connection to pastebin.example:443 from the isolated container at 00:12
  ✗ blocked outbound connection to exfil.example (DNS lookup) from the isolated container at 00:14
```

- Requests through the proxy to a host that isn't allowed (`via: "proxy"`, with the port). The agent gets a
  `403`.
- DNS lookups of names that aren't allowed (`via: "dns"`, no port). This catches code that ignores the proxy
  variables (Node's `fetch`, raw sockets, many SDKs): it looks the name up first, the lookup fails, and the name
  is reported.
- A connection straight to an IP address, with no lookup and no proxy, fails at once ("network unreachable"),
  and nothing leaves the container to see. That one isn't in the report.

`IsolatedResult` has `returncode`, `timed_out`, `stdout`/`stderr` (with `capture=True`), `blocked` (this
command's findings), `egress` (the `(host, port)` pairs the proxy let through), `mcp_url` and `hardened`.

The environment passed in goes through the production-credential tripwire first, with the run's
`credentials()` setting: `"error"` refuses to start the container, `"warn"` warns and records a finding.
Values are passed to `docker run` through the docker CLI's environment (`-e NAME`), so they don't appear in
your process list.

## How it works

```
 agent container ──shares the network namespace of──▶ local sidecar      (internal network only)
   127.0.0.1:<mcp>, :<emulators>, :3128 proxy  ─────▶ gateway sidecar    (internal network + Docker's bridge)
                                                         │ fixed ports only
                                                         ▼
                                      this process: relays to the run's services, egress proxy, DNS findings
```

- A new `--internal` Docker network per sandbox. Internal networks have no default route: no internet, no LAN.
- The **local** sidecar owns the network namespace the agent joins (`--network container:...`). It listens on
  `127.0.0.1` at the run's ports and forwards to the gateway, answers DNS on `127.0.0.1:53`, and adds an
  `unreachable` route for the host's own address on the internal network and removes the namespace's IPv6
  addresses, so services on your machine that listen on every interface can't be reached either
  (`result.hardened`).
- The **gateway** sidecar is the only thing that can reach this machine. It listens on its internal address
  and forwards each port to one relay here; it can't be asked to connect anywhere else.
- Here, on the Docker bridge's address (Linux) or `127.0.0.1` (Docker Desktop, through `host.docker.internal`),
  one relay per service forwards to the run's loopback ports, and the egress proxy makes the allowed
  connections. On Linux they accept connections from the gateway's address only.
- The agent's container drops `NET_ADMIN` and `NET_RAW` and runs with `no-new-privileges`.

Both sidecars run `agentfixture/isolation/sidecar.py`, standard library only, in `python:3.12-alpine` by default
(`sidecar_image=` / `--sidecar-image`: any image with `python3`; the `ip` command is needed for the route).
Everything is labelled `agentfixture.isolation=<id>` and removed when the run stops:
`docker rm -f $(docker ps -aq --filter label=agentfixture.isolation)` cleans up after a crash, and
`docker network prune --filter label=agentfixture.isolation` the networks.

## Options

`run.isolated(cmd, image=..., timeout=None, capture=False, **options)`, or `Isolation(run, image, **options)`
to start the sandbox once and run several commands in it (`with Isolation(run, image) as iso:
iso.run_command(cmd)`):

| Option | CLI | |
|---|---|---|
| `allow` | `--allow HOST` | Hosts the proxy lets through (default: the run's `deny_egress` list). |
| `env` | `-e KEY[=VALUE]` | Extra variables, e.g. your model key. |
| `volumes` | `-v SRC:DST[:ro]` | Mounts; relative `SRC` is resolved from the current folder. |
| `workdir` | `-w DIR` | Working directory in the container. |
| `docker_args` | `--docker-arg ARG` | More `docker run` options (`--user`, `--memory`...). Options that add networks or privileges (`--privileged`, `--cap-add NET_ADMIN`) undo the isolation. |
| `expose` | | More host loopback ports to make reachable, beyond those in `run.environ()`. |
| `mcp` | `--no-mcp` | Serve the run over MCP (default: if `mcp` is installed). |
| `dns` | | Report DNS lookups (default on). |
| `timeout` | `--timeout S` | Kill the container after this long (`returncode` 124, `timed_out`). |

## Requirements and limits

- Docker 20.10 or later, with the daemon running and the default `bridge` network. Without Docker,
  `run.isolated()` raises `IsolationError` with the reason, and `agentfixture isolate` exits 2.
  `agentfixture.isolation.isolation_available()` tells you in advance.
- `tests/integration/test_isolation_docker.py` runs it against real Docker on Linux (GitHub's `ubuntu-latest`).
  On Docker Desktop (macOS, Windows) the gateway reaches the relays through `host.docker.internal`; that path
  isn't covered by CI. Rootless Docker isn't supported yet:
  its bridge isn't on the host, and its `host.docker.internal` doesn't reach the host's loopback by default. It
  fails closed (the agent can't reach the run either), not open.
- A host firewall that drops traffic from Docker bridges to the host (for example `ufw` with a default-deny
  incoming policy) stops the gateway from reaching the relays. Allow the `docker0` interface, or the bridge
  subnet, to this machine.
- Only TCP leaves the container, and only through the relays and the proxy. The proxy speaks HTTP `CONNECT`
  and absolute-form `http://` requests; anything else a client wants to send must tunnel through `CONNECT`.
- One agent container at a time per `run_command` call; use several `Isolation`s for parallel agents. Each
  sandbox uses one Docker network, so very many at once can exhaust Docker's default address pools.
- Stdio MCP servers that a `sandbox` or `real` profile starts (see [PROFILES.md](PROFILES.md)) still run on the
  host, outside the container.
