# Writing an adapter

An adapter wraps an emulator that already exists (a Docker image or a local program) so that each agent run
gets its own copy, with the same tools, action log, snapshots and checks as a virtual component. The
[built-in adapters](ADAPTERS.md) cover Postgres, Mailpit, Backlot, AWS, Google Cloud and Azure. This guide shows
how to write one for another emulator.

Write an adapter when a good emulator exists and you want agents tested against it (WireMock, LocalStack,
MinIO, Keycloak, a vendor's official mock server). If none exists, write a [component](../CONTRIBUTING.md#add-a-component)
instead. If an engine for the domain already exists, a [flavour](FLAVOURS.md) is less work still.

## Start from the scaffold

```bash
pip install agentfixture
agentfixture new adapter wiremock --image wiremock/wiremock:3.9.1 --port 8080 --ready-path /__admin/health \
    --binary wiremock
cd agentfixture-wiremock
pip install -e '.[dev]'
pytest
```

`--image` is the emulator's Docker image (pin a version), `--port` the HTTP port it listens on inside the
container, `--ready-path` a path that answers once it is ready (default `/`), and `--binary` the command that runs
it locally without Docker (optional). The tests pass straight away, with or without Docker:

```
agentfixture-wiremock/
├── pyproject.toml                    # the agentfixture.components entry point: wiremock = "agentfixture_wiremock:Wiremock"
├── README.md
├── src/agentfixture_wiremock/__init__.py   # the adapter, built on agentfixture.adapters.sdk
└── tests/
    ├── standin.py                    # a tiny server that acts like the emulator's API, for the unit tests
    ├── test_adapter.py               # unit tests: fake docker CLI + stand-in, conformance, local-binary mode
    └── test_docker.py                # the real image; skipped when Docker isn't running
```

The generated adapter already works with any HTTP emulator: each run starts a container, waits for
`--ready-path`, hands agent code `WIREMOCK_URL` (a recording proxy's address) through `run.environ()`, offers two
generic tools (`api_get`, and `api_send`, which is marked mutating), supports snapshots and removes the container
when the run stops. Everything left to do is marked `TODO`.

## The contract

Every adapter must:

- **start its emulator when the run starts and stop it when the run stops**, as a Docker container (ports
  published on `127.0.0.1` only) or a local process. Runs never share an emulator.
- **point agent code at it through `run.environ()`**, and return `{}` outside a run.
- **expose tools** that are logged in the action log, with `mutating` set on the ones that change something.
- **support `snapshot()` / `restore()`**, so `run.reset()` works between trials.
- **keep the final state readable after the run stops**, for reports and checks.
- **report `mode = "emulator"`**.
- **pass the conformance kit** (`agentfixture.testkit.conformance`), which also runs it with outbound network
  blocked.
- **put a recording proxy in front of the emulator** (with `record=True`, the default), so requests agent code
  sends straight to it are in the action log, and accept `record=False`.

`agentfixture.adapters.sdk.Adapter` does all of this. You describe the emulator, write the tools and say what its
state is.

## A worked example: WireMock

Here is the generated adapter after its TODOs are done. WireMock serves stubbed HTTP endpoints; its admin API
(`/__admin/...`) lists, adds and resets them.

```python
from __future__ import annotations

from typing import Any

from agentfixture.adapters.sdk import Adapter, ServiceError, tool_error
from agentfixture.sdk import State, ToolError, tool


class Wiremock(Adapter):
    """Stubbed HTTP endpoints served by WireMock: list them and add new ones."""

    name = "wiremock"
    image = "wiremock/wiremock:3.9.1"
    container_ports = {"port": 8080}
    binary_args = ["--port", "{port}"]          # Wiremock(binary=["java", "-jar", "wiremock-standalone.jar"])
    ready_path = "/__admin/health"
    examples = [("add_stub", {"url": "/hello", "body": "hi"}), ("list_stubs", {})]

    def __init__(self, stubs: list[dict[str, Any]] | None = None, **kw: Any):
        super().__init__(**kw)
        self.stubs = list(stubs or [])          # seed data, loaded by prepare()

    def environ(self) -> dict[str, str]:
        return {"WIREMOCK_URL": self.agent_url()} if self.running else {}

    def prepare(self) -> None:                  # after the emulator answers, and again after each reset
        for stub in self.stubs:
            self._add(stub["url"], stub["body"], stub.get("status", 200))

    def reset_emulator(self) -> None:           # much faster than the default restart
        self.request("POST", "/__admin/reset")
        self.prepare()

    def read_state(self) -> dict[str, Any]:
        resp = self.request("GET", "/__admin/mappings")
        if not resp.ok:
            raise ServiceError(f"WireMock answered {resp.status} to GET /__admin/mappings")
        # leave out WireMock's ids, which differ from run to run
        stubs = [{"url": m["request"].get("url"), "status": m["response"].get("status", 200),
                  "body": m["response"].get("body", "")} for m in resp.json()["mappings"]]
        return {"stubs": sorted(stubs, key=lambda s: str(s["url"]))}

    def _add(self, url: str, body: str, status: int) -> dict[str, Any]:
        resp = self.request("POST", "/__admin/mappings", json={
            "request": {"method": "GET", "url": url}, "response": {"status": status, "body": body}})
        if not resp.ok:
            raise tool_error(resp, "add_stub")
        return {"url": url, "status": status}

    @tool
    def list_stubs(self, s: State) -> list[dict[str, Any]]:
        """List the stubbed URLs with the status and body each one answers with."""
        return self.read_state()["stubs"]

    @tool(mutating=True)
    def add_stub(self, s: State, url: str, body: str, status: int = 200) -> dict[str, Any]:
        """Make GET url answer with body and status."""
        if not url.startswith("/"):
            raise ToolError("invalid_url", "url must start with /")
        return self._add(url, body, status)
```

Using it:

```python
from agentfixture import Env
from agentfixture_wiremock import Wiremock

env = Env.builder("t").with_(Wiremock(stubs=[{"url": "/ping", "body": "pong"}])).deny_egress().build()
with env.run() as run:
    run.call("wiremock_add_stub", {"url": "/hello", "body": "hi"})
    my_agent(env={**os.environ, **run.environ()})            # its requests to WIREMOCK_URL are logged
    run.check(run["wiremock"].stubs.where(url="/hello").exists(), "the stub is there")
    run.check(not run.direct.where(operation__startswith="POST /__admin").exists(), "the agent added no stubs itself")
```

### Describing the emulator

| Class attribute | What it is |
|---|---|
| `image` | The Docker image. Pin a tag or a digest, never `:latest`. `Adapter(image=...)` overrides it. |
| `container_ports` | Port name -> port inside the container, e.g. `{"port": 8080}` or `{"smtp": 1025, "http": 8025}`. Each is published on `127.0.0.1` at a free host port. |
| `container_env`, `container_command` | The container's environment and the command after the image. |
| `binary_args`, `binary_env` | Local mode: with `Adapter(binary="cmd")` the emulator runs as `[cmd, *binary_args]`; `{port}` (or `{<port name>}`) becomes a free port. |
| `http_ports` | The ports that speak HTTP (default `("port",)`): each gets a recording proxy, and the default `environ()` hands out the first. |
| `ready_path` | Polled on the first HTTP port once it opens, until it answers (any status). A container's port opens before the program inside listens. `None` waits for the port only. |

The constructor takes `name`, `image`, `binary`, `docker` (the docker CLI to use), `timeout` (startup, seconds),
`record` (the recording proxy, default on) and the usual component options (`examples`, `summary`). For anything
the attributes can't say, override `make_service()` and return a `Container`, a `Process` or a `SessionProcess`
(a process whose children are stopped with it: `npx`, `gcloud`, wrapper scripts).

### Hooks

| Hook | Default | Override it to |
|---|---|---|
| `prepare()` | nothing | create what must exist and load seed data. It runs after the emulator answers and after every reset. |
| `read_state()` | `{}` | return the emulator's state as a dict: it is `dump()`, what `run["name"].<key>` reads (lists become queries), what reports show and what the final state keeps. Leave out ids and times that differ between runs. |
| `environ()` | `<NAME>_URL` for the first HTTP port | hand out what the emulator's client libraries read (endpoint variables, fake credentials). Use `agent_url()`, not `url()`, and return `{}` when not `running`. |
| `reset_emulator()` | restart the emulator, then `prepare()` | call the emulator's reset endpoint: a restart works for any emulator but is as slow as a start. |
| `capture()` / `restore_state(snap)` | replay (below) | use the emulator's own snapshots, if it has them (Postgres template databases, for example). Override both. |
| `start_recording(recorder)` | an HTTP proxy per `http_ports` | add `record_smtp(port)` or `record_postgres(port)` for other protocols. |
| `summarizer(port)` | `<name>.<METHOD> <path>` | name requests the way the emulator's API does (see below). |
| `is_ready()` | `ready_path` answers | check readiness some other way. |

The built-in Mailpit adapter (`src/agentfixture/adapters/mailpit.py`) is built on `Adapter` too: two ports (SMTP
and HTTP), an SMTP recording proxy, seed data in `prepare()` and its own `capture()` / `restore_state()`.

**Snapshots by replay.** By default `snapshot()` notes how many mutating tool calls have been made and what
`read_state()` shows. `restore()` calls `reset_emulator()` and makes the earlier calls again. If the state then
differs from the snapshot (because agent code changed the emulator directly, which can't be replayed), it warns.
That is why tools that change anything must be `mutating=True`. With the default restart, the emulator comes back
on new host ports; the recording proxies keep theirs, so agent code's addresses keep working (with `record=False`
they change).

### Helpers

`running`, `service` (the running `Container` or `Process`), `port(name)` and `url(name)` (the emulator itself,
for the adapter's own requests), `agent_port(name)` and `agent_url(name, path)` (the recording proxy, for agent
code), `request(method, path, json=..., headers=...)` (an HTTP request straight to the emulator, never logged as
something the agent did; HTTP errors come back as a `Response`, an emulator that doesn't answer raises
`ServiceError`) and `tool_error(response, what)` (turns an error response into a `ToolError` the agent can read).

## Recording what agent code sends

With `record=True`, each HTTP port gets a recording proxy and `agent_url()` points at it. Requests through it are
logged as actions of the component with `kind="direct"`, and checks read them from `run.direct`. The adapter's own
requests (`request()`, `prepare()`, `read_state()`) go to the emulator directly and are never logged as the agent's.
See [Recording direct calls](ADAPTERS.md#recording-direct-calls) for what is recorded and redacted.

By default a request is named `<service>.<METHOD> <path>` and anything but `GET`, `HEAD` and `OPTIONS` counts as a
change. Name them the way the emulator's API does with a summarizer; returning `None` leaves a request out:

```python
from agentfixture.adapters.sdk import summaries


def wiremock_ops(req, resp):
    if req.path == "/__admin/health":
        return None                                          # health checks aren't worth logging
    if req.path.startswith("/__admin/mappings"):
        verb = {"GET": "ListStubs", "POST": "AddStub", "DELETE": "DeleteStub"}.get(req.method, req.method)
        return summaries.Summary("wiremock", verb, mutating=req.method != "GET")
    return summaries.Summary("wiremock", f"{req.method} {req.path}")   # calls to the stubs themselves


class Wiremock(Adapter):
    ...
    def summarizer(self, port):
        return wiremock_ops
```

## Testing

Adapters are tested at three levels. The scaffold sets up all three.

**Unit tests, without Docker.** `agentfixture.testkit.fake_docker` writes a stand-in `docker` executable: `docker
run` starts a local process on the host ports the adapter published, `docker rm -f` stops it, and every command line
is logged. Give it the server that stands in for your image:

```python
import sys
from agentfixture.testkit.fake_docker import fake_docker

STANDIN = [sys.executable, "tests/standin.py", "{port}"]

def test_container_mode(tmp_path):
    docker = fake_docker(tmp_path, servers={Wiremock.image: STANDIN})
    with Env.builder("t").with_(Wiremock(docker=str(docker.path))).build().run() as run:
        ...
    assert docker.runs()[0]["ports"] == {8080: ...} and docker.running() == []
```

The stand-in (`tests/standin.py`) is a small server that answers the requests your tools, `prepare()` and
`read_state()` send, with the same paths and answers as the real emulator, and nothing more. Build it on
`agentfixture.testkit.fake_docker.serve` / `StandInServer`, which skip the reverse DNS lookup `http.server` does at
startup (it can stall for longer than an adapter's startup timeout on macOS CI runners). Images without a server
get one that answers `200 {}` to everything; `fail=[...]` makes `docker run` fail for some images. Test local mode
by passing the stand-in as the binary: `Wiremock(binary=[sys.executable, "tests/standin.py"])`.

**Conformance.** `conformance(Wiremock(docker=...))` starts the adapter twice, runs its `examples`, checks the
action log, honest `mutating` flags, `restore()` and isolation between runs, with outbound network blocked. Put a
mutating tool in `examples`, so restore is checked on a change.

**Real Docker.** `tests/test_docker.py` runs the real image and is skipped when Docker isn't running
(`docker_available()`). It is what keeps the stand-in honest, so run it in CI: GitHub's `ubuntu-latest` runners
have Docker. Check that no container is left behind (`docker ps -q --filter name=<adapter.service.name>`).

## Publishing

Adapters are best published as their own package, `agentfixture-<name>` on PyPI: the scaffold's `pyproject.toml`
registers it under the `agentfixture.components` entry point, so `agentfixture components`, `agentfixture.yaml`
and scenario files find it once installed. Then open a PR adding it to the community list in the README.

Widely used emulators can also be proposed for this repository (an issue first, please). Built-in adapters live in
`src/agentfixture/adapters/`, register in `pyproject.toml`, keep the core's only dependency as pydantic (anything
else goes behind an extra) and need the same three levels of tests: see `tests/unit/test_adapter_sdk.py` and
`tests/integration/test_adapters_containers.py`.

## Checklist

- [ ] The image is pinned (a tag or a digest) and `container_ports` publishes only what agent code needs.
- [ ] `ready_path` (or `is_ready()`) waits until the emulator really answers, not just until the port opens.
- [ ] `environ()` hands out `agent_url()` addresses, plus the variables the emulator's client libraries read, and
      `{}` outside a run. Fake credentials only, never real ones.
- [ ] Tools are named after the emulator's real operations, have docstrings a model can act on, raise `ToolError`
      for what the emulator rejects (`tool_error(resp, ...)`), and the ones that change anything are `mutating=True`.
- [ ] `read_state()` returns the state checks need, without ids or times that differ between runs.
- [ ] `restore()` works: `reset_emulator()` uses the emulator's reset endpoint if it has one, or `capture()` /
      `restore_state()` use its snapshots.
- [ ] Requests agent code sends are recorded, with readable names (`summarizer()`), and `record=False` works.
- [ ] `examples` include a mutating tool, and `conformance()` passes.
- [ ] Unit tests pass without Docker (fake docker and a stand-in), the real-Docker test passes where Docker runs,
      and no container is left behind.
- [ ] The README says what the emulator is, what it needs (Docker, or the local program) and what agent code gets.

## What is stable

The names in `agentfixture.adapters.sdk.__all__`, with the hooks and helpers of `Adapter` described above, and
`agentfixture.testkit.fake_docker`'s `fake_docker`, `FakeDocker`, `StandInServer` and `serve`, are the public API
for adapter authors. Everything else under `agentfixture.adapters` (modules starting with `_`, the built-in
adapters' private methods) is internal and can change in any release.
