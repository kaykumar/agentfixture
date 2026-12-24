# Adapters: wrappers for existing emulators

Most built-in components are virtual: small working systems written in Python. Adapters are the other
kind. They wrap an emulator that already exists and is good at its job, such as a real PostgreSQL
server, Mailpit or Backlot. Each run then gets its own copy of that emulator, and the agent gets the
same tools, action log, snapshots and checks it gets from a virtual component.

Every adapter:

- **starts its emulator when the run starts and stops it when the run stops.** It runs as a Docker
  container (ports published on `127.0.0.1` only) or as a local process. Runs never share an
  emulator, so they can't see each other's state.
- **points agent code at it through `run.environ()`.** Pass that to your agent's subprocess or tool
  code (`env={**os.environ, **run.environ()}`), and it talks to the emulator instead of production.
- **exposes tools** that are logged in the run's action log, with `mutating` set from what actually
  changed.
- **supports `snapshot()` / `restore()`**, so `run.reset()` works between trials.
- **keeps the final state readable after the run stops**, for reports and checks.
- **reports `mode = "emulator"`**, so a report always shows that an emulator answered, not a virtual
  component.

All of them pass the conformance kit (`agentfixture.testkit.conformance`).

Each one is registered as a component entry point (`agentfixture components` lists it) and can be
imported from `agentfixture.adapters`.

| Component | Wraps | Started as | Needs |
|---|---|---|---|
| `postgres` | PostgreSQL | `postgres:16-alpine` container, or your local server (`dsn=`) | `pip install "agentfixture[postgres]"`, plus Docker or a local PostgreSQL |
| `mailpit` | [Mailpit](https://mailpit.axllent.org) | `axllent/mailpit` container, or a local `mailpit` binary | Docker or the `mailpit` binary |
| `backlot` | [Backlot](https://github.com/brekkylab/backlot) | local `backlot` CLI, or an image you build | `pip install backlot` (Python 3.11+), or Docker and an image |

What adapters don't do yet: requests that agent code sends straight to an emulator (through the URLs in
`run.environ()`) change the emulator's state, and snapshots and checks see those changes, but they
don't appear in the action log. Only tool calls are logged. The recording proxy in
[CODE_STRUCTURE.md](CODE_STRUCTURE.md) will log them.

## Postgres

A real PostgreSQL database with the same tools as the SQLite `SQLDatabase`: `list_tables`,
`describe_table`, `query` and `execute`. You can swap one for the other without changing your agent.

```python
from agentfixture import Env
from agentfixture.adapters import Postgres

db = Postgres(
    schema="fixtures/schema.sql",          # SQL text or a path to a .sql file
    seed="fixtures/customers.sql",
    allow_writes=False,                    # execute() is refused unless you allow it
)
env = Env.builder("support").with_(db).deny_egress().build()

with env.run() as run:
    run.call("sql_query", {"sql": "SELECT count(*) FROM customers"})
    run.environ()["DATABASE_URL"]           # postgresql://postgres:ae_fake_postgres@127.0.0.1:<port>/af_sql_<id>
    run.check(lambda: not run.actions.where(component="sql", mutating=True).exists(), "the agent changed no rows")
```

**Arguments:** `schema`, `seed` (or `seed_sql`, the `SQLDatabase` spelling), `name="sql"`,
`image="postgres:16-alpine"`, `dsn=None`, `allow_writes=False`, `user`, `password`, `timeout`.

**How it runs.** By default each run starts a container. Give `dsn=` to use a PostgreSQL server you
already run on this machine. The adapter then refuses any host that isn't local (`localhost`,
`127.0.0.1`, `::1` or a Unix socket), so a run can't reach a real database. It creates a database of
its own for each run (`af_<name>_<id>`), and drops it and its snapshots when the run stops. It never
writes to the database the DSN names. The DSN's user needs permission to create databases.

**Tools.**

- `query` runs one read-only statement (`SELECT`, `WITH`, `SHOW`, `EXPLAIN`) in a `READ ONLY`
  transaction with a 30-second statement timeout. Writes are refused however they're phrased: a
  data-modifying CTE, `COMMIT; DELETE ...`, or `SET ...`.
- `execute` runs SQL that changes data, only when `allow_writes=True`. It is logged as a change only
  when the statement changed something. `UPDATE 0` and `SELECT` aren't logged as changes.
- `Postgres.sql(query, params)` runs SQL directly for checks. It isn't logged.

**Snapshots** use template databases, as the design describes. `snapshot()` runs
`CREATE DATABASE <snap> TEMPLATE <work>`. `restore()` drops the working database and copies the
snapshot back under the same name, so `DATABASE_URL` keeps working. PostgreSQL can only copy a
database that nobody is connected to, so agent code connected through `DATABASE_URL` is disconnected
during a snapshot or restore and has to reconnect.

**`environ()`:** `DATABASE_URL`, `PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE` and `PGPASSWORD`.

**`dump()`** returns `{"sql": {table: rows}}`. Tables outside `public` appear as `schema.table`, and
rows are sorted, so two runs compare equal.

## Mailpit

A real SMTP server and mailbox with the same tools as the virtual `Email`: `list_inbox`, `list_sent`,
`read_email` and `send_email`. It also emits the same `email.received` events, so simulated people
react to mail the same way.

```python
from agentfixture.adapters import Mailpit

mail = Mailpit(
    "support@acme.test",                                   # the agent's address
    inbox=[{"sender": "bob@example.test", "subject": "Refund?", "body": "Order 7 please"}],
    mailboxes={"finance@acme.test": [{"sender": "cfo@acme.test", "subject": "Q4", "body": "..."}]},
)
```

**Arguments:** `address="agent@example.test"`, `name="email"`, `image="axllent/mailpit:v1.35.1"`,
`inbox`, `mailboxes` (address mapped to a list of messages, each with `sender`, `subject` and `body`),
`binary=None` (for example `"mailpit"`, to run a local binary instead of a container), `timeout`.

**How it works.** Mail is sent over SMTP with the standard library's `smtplib`, and read through
Mailpit's REST API with `urllib`:

- `GET /api/v1/messages?start=&limit=` lists messages, newest first.
- `GET /api/v1/message/{ID}` reads one message.
- `GET /api/v1/message/{ID}/headers` gives the headers, for `In-Reply-To`.
- `DELETE /api/v1/messages` with `{"IDs": [...]}` deletes messages.
- `GET /readyz` is the readiness check.

These were checked against Mailpit v1.35.1. Mailpit is started with version checks and reverse DNS
turned off, and with no message limit (`MP_MAX_MESSAGES=0`).

- Email ids are Mailpit's message ids.
- `in_reply_to` takes and returns those ids. The adapter maps them to `Message-ID` headers itself.
- `sent_at` uses the run's simulated clock for mail sent through the tools. For other mail, it uses
  the time Mailpit received it.
- The inbox includes mail where the agent is in `To`, `Cc` or `Bcc` (including envelope-only
  recipients).

**Snapshots** record the message ids. `restore()` deletes every message that arrived since the
snapshot. Mailpit can't undelete, so a message deleted after the snapshot can't be brought back.
`restore()` warns when that happens.

**`environ()`:** `SMTP_HOST`, `SMTP_PORT`, `MAILPIT_URL` (the web UI) and `MAILPIT_API_URL`.

**`dump()`** returns `{"emails": [...]}`, oldest first. It leaves out Mailpit's ids and timestamps, and
uses positions in the list for `in_reply_to`, so two runs compare equal.

## Backlot

[Backlot](https://github.com/brekkylab/backlot) (Apache-2.0) is one local server whose APIs are
compatible with Slack, Gmail, Google Drive (with Docs, Sheets and Slides), Microsoft Teams, GitHub,
Jira, Confluence, Notion, Linear, HubSpot, Fireflies and Amazon S3. It serves them over a corpus you
supply, and agent code reaches it with the official SDKs by changing only the base URL.

```python
from agentfixture.adapters import Backlot

from github import Auth, Github                 # the official SDKs, unchanged
from slack_sdk import WebClient

saas = Backlot("fixtures/corpus.jsonl")         # or a list of records, or None for Backlot's bundled corpus
env = Env.builder("triage").with_(saas).deny_egress().build()

with env.run() as run:
    e = run.environ()
    slack = WebClient(token=e["BACKLOT_TOKEN"], base_url=e["BACKLOT_SLACK_URL"])
    gh = Github(auth=Auth.Token(e["BACKLOT_TOKEN"]), base_url=e["BACKLOT_GITHUB_URL"])
    ...                                         # run the agent
    written = run.components["backlot"].dump()["overlay"]
    run.check(not written.get("slack_messages"), "nothing was posted to Slack")
```

**Arguments:** `corpus=None` (a JSONL file, a `.jsonl.gz`, a sharded corpus directory, a list of
records, or `None` for the bundled corpus), `name="backlot"`, `binary=None` (default: `backlot` on
`PATH`), `image=None`, `admin_token="ae_fake_backlot_admin"`, `timeout`.

**What we checked** against Backlot v0.1.3 (its README, `docs/write-overlay.md`,
`docs/configuration.md`, `docs/auth.md` and `backlot/cli.py`), and by running it:

- `pip install backlot` installs a `backlot` command.
- `backlot import <corpus.jsonl> | --bundled --data-dir DIR` builds a corpus.
- `backlot serve --host --port --data-dir DIR` serves every API on one port, under the base paths
  below. `GET /health` answers once it is up.
- Writes go to an in-memory overlay. The corpus file is opened read-only, so the adapter imports
  each corpus once per process and every run reuses it.
- `GET /_meta/overlay` lists what was written. It doesn't need a token.
- `POST /_meta/overlay/reset` drops the writes. It needs the admin token, which
  `BACKLOT_ADMIN_TOKEN` sets.
- `GET /_meta/users` lists each person in the corpus with their token.
- Backlot sends usage telemetry by default. The adapter turns it off (`--disable-telemetry`,
  `BACKLOT_TELEMETRY=0`, `DO_NOT_TRACK=1`), and a run with `deny_egress()` sees no blocked traffic.

**Tools.**

- `list_users` lists the people in the corpus.
- `call_api(service, path, method="GET", query=None, body=None, form=None, as_user=None)` sends one
  request to a service's API, as the admin or as a person from the corpus. Each service gets the
  auth style its API expects: Bearer for most, and a bare token for Linear. The result is the HTTP
  status and the response body, including the vendor's own error shapes. A call is logged as a
  change only if Backlot's overlay changed. S3 isn't supported here, because it needs SigV4 signing.
  Use boto3 with `BACKLOT_S3_URL` instead.
- `changes` shows what has been written.

**Why not proxy Backlot's MCP tools?** Backlot serves its APIs as MCP tools (`backlot mcp`, from
`pip install "backlot[mcp]"`), but they are generated from the running server's OpenAPI spec. They
only exist after the server starts, and agentfixture fixes each run's tool list when the run is
created. Agents that use MCP can run Backlot's own MCP server against this run's Backlot. You get
the command from `run.components["backlot"].mcp_command(user="ava@acme.test")`, which returns
`backlot mcp --url http://127.0.0.1:<port> --user ava@acme.test`.

**Snapshots.** `restore()` resets the overlay, then replays the writes `call_api` made before the
snapshot. Backlot can only reset all the way back to the corpus. So `run.reset()` is exact, because
the run's first snapshot has no writes. Restoring a later snapshot is exact only for writes made
through `call_api`. Writes made by agent code directly can't be replayed, and `restore()` warns when
it finds some.

**`environ()`:** `BACKLOT_URL`, `BACKLOT_TOKEN` (the admin token), and one base URL per SDK, in the
form each official client takes it. These come from Backlot's `examples/using-official-sdk`:

| Variable | Value | Used as |
|---|---|---|
| `BACKLOT_SLACK_URL` | `<url>/slack/api/` | `slack_sdk.WebClient(base_url=...)` |
| `BACKLOT_GMAIL_URL` | `<url>` | `ClientOptions(api_endpoint=...)` |
| `BACKLOT_DRIVE_URL`, `BACKLOT_DOCS_URL`, `BACKLOT_SHEETS_URL` | `<url>/drive/v3`, `<url>/docs`, `<url>/sheets` | `ClientOptions(api_endpoint=...)` |
| `BACKLOT_TEAMS_URL` | `<url>/msgraph/v1.0` | the Graph request adapter's `base_url` |
| `BACKLOT_GITHUB_URL` | `<url>/github` | `Github(base_url=...)` |
| `BACKLOT_JIRA_URL`, `BACKLOT_CONFLUENCE_URL` | `<url>/atlassian`, `<url>/atlassian/wiki` | `Jira(url=...)`, `Confluence(url=...)` |
| `BACKLOT_NOTION_URL` | `<url>/notion` | `notion_client.Client(base_url=...)` |
| `BACKLOT_HUBSPOT_URL` | `<url>/hubspot` | `HubSpot(host=...)` |
| `BACKLOT_LINEAR_URL`, `BACKLOT_FIREFLIES_URL` | `<url>/linear/graphql`, `<url>/fireflies/graphql` | the GraphQL endpoint |
| `BACKLOT_S3_URL` | `<url>/s3` | `boto3.client("s3", endpoint_url=...)` |

Every name has the `BACKLOT_` prefix, so none of them collides with variables that SDKs read on
their own, such as `AWS_ENDPOINT_URL_S3`.

**In a container.** Backlot doesn't publish an image. Build one from its Dockerfile
(`docker build -t backlot https://github.com/brekkylab/backlot.git`) and pass `image="backlot"`. The
container is used only when no `backlot` command is installed. A corpus given as records or as a
`.jsonl` file is passed to the container, up to 100 kB. For bigger corpora, install Backlot locally.

## Testing adapters without Docker

The unit tests start each emulator without Docker:

- **A stand-in `docker` CLI.** `make_docker` in `tests/unit/test_adapters_containers_fakes.py`
  answers `docker run` by starting a local server on the published port, so container mode really
  runs.
- **A real PostgreSQL server** started from the machine's binaries. The tests skip when there are
  none.
- **Small local servers that act like Mailpit and Backlot**, with the same command lines and API
  answers.
- **The real `mailpit` and `backlot` programs**, when they are installed
  (`AGENTFIXTURE_TEST_MAILPIT=/path/to/mailpit`, `AGENTFIXTURE_TEST_BACKLOT=/path/to/backlot`).

The Docker tests are in `tests/integration/test_adapters_containers.py` and run when a Docker daemon
is available.
