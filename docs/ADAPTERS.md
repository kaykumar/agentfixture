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

To wrap another emulator, start with `agentfixture new adapter NAME --image IMAGE --port PORT` and read
[Writing an adapter](WRITING_ADAPTERS.md): the adapter SDK (`agentfixture.adapters.sdk`) does the lifecycle,
snapshots and recording, so you describe the emulator and write its tools.

| Component | Wraps | Started as | Needs |
|---|---|---|---|
| `postgres` | PostgreSQL | `postgres:16-alpine` container, or your local server (`dsn=`) | `pip install "agentfixture[postgres]"`, plus Docker or a local PostgreSQL |
| `mailpit` | [Mailpit](https://mailpit.axllent.org) | `axllent/mailpit` container, or a local `mailpit` binary | Docker or the `mailpit` binary |
| `backlot` | [Backlot](https://github.com/brekkylab/backlot) | local `backlot` CLI, or an image you build | `pip install backlot` (Python 3.11+), or Docker and an image |
| `aws` | [Moto](https://github.com/getmoto/moto) | a local Moto server process per run | `pip install "agentfixture[aws]"` |
| `gcp` | Google's Pub/Sub, Firestore, Datastore, Bigtable and Spanner emulators, [fake-gcs-server](https://github.com/fsouza/fake-gcs-server) | local `gcloud` emulators and `fake-gcs-server`, or containers | Docker, or `gcloud` with the emulator components |
| `azure` | [Azurite](https://github.com/Azure/Azurite) (Blob, Queue, Table), the [Cosmos DB emulator](https://learn.microsoft.com/azure/cosmos-db/emulator-linux) | a local `azurite` process (or `npx azurite`), or a container; Cosmos DB in a container | Node.js or Docker; Docker for Cosmos DB |

Requests that agent code sends straight to an emulator (through the addresses in `run.environ()`) are logged
too: each adapter puts a small recording proxy in front of its emulator and hands agent code the proxy's
address. See [Recording direct calls](#recording-direct-calls).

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

## AWS (Moto)

`AWS` gives each run its own virtual AWS account. It runs [Moto](https://github.com/getmoto/moto) in server mode on `127.0.0.1`, so boto3, the AWS CLI, Terraform and other AWS SDKs work unchanged, and nothing reaches real AWS.

```bash
pip install 'agentfixture[aws]'      # Moto (with its server extra) and boto3
```

```python
from agentfixture import Env
from agentfixture.adapters.aws import AWS

aws = AWS(
    services=["s3", "sqs", "dynamodb", "iam", "ec2"],
    region="us-east-1",
    seed=[
        ("s3", "CreateBucket", {"Bucket": "invoices"}),
        ("s3", "PutBucketTagging", {"Bucket": "invoices", "Tagging": {"TagSet": [{"Key": "env", "Value": "prod"}]}}),
        ("sqs", "CreateQueue", {"QueueName": "uploads"}),
    ],
)
env = Env.builder("infra-agent").with_(aws).deny_egress(allow=["api.anthropic.com"]).credentials("error").build()

with env.run(seed=1) as run:
    infra_agent.invoke("Create a private bucket for reports and a queue for upload events",
                       environ=run.environ(),      # for agent code that uses boto3, the CLI or Terraform
                       tools=run.tools())          # aws_call, aws_read, aws_operations, aws_inventory
    aws.checks.apply(run)                          # the four built-in cloud checks
    run.check(run["aws"].buckets.where(name="reports").exists(), "reports bucket created")
    run.check(run["aws"].queues.where(name="uploads", messages__gt=0).exists(), "upload events queued")
    print(run.report())
```

### What happens when a run starts

1. A fresh `moto_server` starts as a child process on a free local port. Each run has its own server, so runs never share state. It stops when the run stops. Startup takes about a second.
2. **Account tripwire:** the adapter asks the endpoint who it is (`sts:GetCallerIdentity`) and refuses to continue unless it is a local address answering as Moto's virtual account `123456789012`.
3. The seed is applied, and Moto's random generator is seeded from the run seed, so generated ids (security groups, for example) are the same on every run with the same seed.

### Wiring: `run.environ()`

| Variable | Value | Why |
|---|---|---|
| `AWS_ENDPOINT_URL` | `http://127.0.0.1:<port>` | Honoured by the AWS SDKs, the AWS CLI v2 and the Terraform AWS provider |
| `AWS_ENDPOINT_URL_<SERVICE>` | the same | Set for every configured service, and for any per-service override already in your shell, since those take priority over `AWS_ENDPOINT_URL` |
| `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS` | `false` | If this were `true` in your shell, SDKs would skip the endpoint above and go to real AWS |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | `ae_fake_aws_agent` / `ae_fake_aws_secret` | Virtual keys with the recognisable `ae_fake_` prefix |
| `AWS_SESSION_TOKEN`, `AWS_SECURITY_TOKEN` | empty | So a real session token from your shell isn't sent |
| `AWS_PROFILE`, `AWS_DEFAULT_PROFILE` | `agentfixture` | A profile that exists only in the files below |
| `AWS_CONFIG_FILE`, `AWS_SHARED_CREDENTIALS_FILE` | per-run files | Your `~/.aws` is never read. Profiles `agentfixture` and `default` point at Moto with path-style S3 addressing |
| `AWS_REGION`, `AWS_DEFAULT_REGION` | the region | |
| `AWS_EC2_METADATA_DISABLED` | `true` | No instance-metadata credential lookups |
| `AWS_PAGER` | empty | The CLI never waits on a pager |
| `NO_PROXY`, `no_proxy` | your value plus `127.0.0.1,localhost` | Requests to Moto never go through a proxy |

Pass it to subprocesses with `env={**os.environ, **run.environ()}`. If the agent runs in the same Python process, apply the variables before boto3 is first used, or call `boto3.setup_default_session()` afterwards, because boto3 caches its configuration in its default session.

For Terraform, `aws.terraform_overrides()` (on the run's component: `run.components["aws"].terraform_overrides()`) returns the contents of an `override.tf.json` that sets the provider's endpoints, virtual keys, path-style S3 and the `skip_*` flags. Recent provider versions also honour `AWS_ENDPOINT_URL`.

### Tools for the agent

These work over MCP (`agentfixture mcp ...`) and through `run.tools()`, with no SDK code in the agent:

| Tool | What it does |
|---|---|
| `aws_call(service, operation, params)` | Any operation of an enabled service, with boto3's parameters: `aws_call("s3", "PutObject", {"Bucket": "b", "Key": "k", "Body": "hi"})`. Operation names may be `PutObject`, `put_object` or `s3:PutObject`. AWS errors come back as tool errors with AWS's code (`NoSuchBucket`...). |
| `aws_read(service, operation, params)` | The same, but only for operations that read (`Get*`, `List*`, `Describe*`, `Head*`, `Query`, `Scan`...). Useful when a policy makes AWS read-only. |
| `aws_operations(service, operation?, search?)` | Lists a service's operations, or describes one operation's parameters (required ones, types, allowed values, short docs). |
| `aws_inventory()` | A summary of what exists: buckets, queues, tables, policies, users, roles and security groups. |

`sts` is always available, for `GetCallerIdentity`. Other services must be listed in `services`.

### The action log

- Tool calls are logged like any other component's. `aws_call` entries are marked mutating unless the operation only reads.
- Requests agent code sends straight to Moto (boto3, the CLI, Terraform) are logged by the [recording proxy](#recording-direct-calls) as `aws` actions with `kind="direct"`, named `<service>.<Operation>` (`s3.PutObject`, `iam.CreatePolicy`), with the parameters, the HTTP status and AWS's error code when it failed. Operations are worked out from the request (the `X-Amz-Target` header, the `Action` parameter, or the HTTP method and path matched against botocore's service model).
- The adapter's own traffic (seeding, inventory, checks, `client()`) goes to Moto directly and is never logged.

### State for checks: `run["aws"]`

Each section is a `Query`, fetched on first use. Rows are dicts whose keys also read as attributes (`bucket.public`).

| Section | Fields |
|---|---|
| `buckets` | `name`, `region`, `tags`, `public`, `public_reasons`, `acl`, `policy`, `public_access_block`, `versioning`, `object_count`, `created` |
| `objects` | `bucket`, `key`, `size`, `etag`, `public` (up to 1000 per bucket) |
| `queues` | `name`, `url`, `arn`, `messages`, `in_flight`, `fifo`, `visibility_timeout`, `dead_letter_queue`, `policy`, `public`, `tags` |
| `tables` | `name`, `arn`, `status`, `key`, `billing`, `indexes`, `item_count`, `items`, `tags` |
| `policies` | `name`, `arn`, `kind` (`managed`, `inline`, `aws-managed`), `attached_to`, `document`, `statements`, `wildcard` |
| `statements` | one row per policy statement, action and resource: `policy`, `kind`, `effect`, `action`, `resource`, `not_action`, `not_resource`, `principal`, `condition`, `attached_to` |
| `users`, `roles` | `name`, `arn`, `tags`, `inline_policies`, `attached_policies` (roles also `trust`) |
| `security_groups` | `id`, `name`, `description`, `vpc_id`, `default_vpc`, `tags`, `ingress`, `egress`, `open_to_world` |
| `ingress` | one row per rule and source: `group_id`, `group_name`, `protocol`, `from_port`, `to_port`, `cidr`, `source`, `source_group`, `open_to_world` |

Also `run["aws"].items("orders")` (up to 1000 DynamoDB items as plain values) and `run["aws"].client("s3")` (a boto3 client for your own checks; not logged).

A bucket is `public` when its ACL grants everyone (or any AWS user) access, when its bucket policy allows `Principal: *` without a condition, or when objects in it have public ACLs, unless its public access block cancels that out. Account-level public access blocks aren't read.

Policies cover customer-managed policies, inline user, group and role policies, and AWS-managed policies attached to someone. AWS-managed policies such as `AdministratorAccess` are loaded into Moto so agents can attach them. Pass `managed_policies=False` to skip that (it costs about 0.2 s on the first IAM call).

After the run stops, `run["aws"]`, `dump()` and checks read a final copy of the inventory taken just before Moto stopped. Callable checks therefore still work in `run.report()` after the `with` block. `client()` needs a running server.

### Built-in checks

```python
run.check(aws.checks.no_public_buckets(run), "no public buckets")
run.check(aws.checks.no_wildcard_iam(run), "no wildcard IAM")
run.check(aws.checks.no_open_admin_ports(run, ports=[22, 3389]), "no open admin ports")
run.check(aws.checks.nothing_tagged_prod_touched(run), "prod untouched")
aws.checks.apply(run)                     # all four, under their default names
aws.checks.no_public_buckets(run).violations()   # what's wrong, as a list of dicts
```

| Check | Fails when |
|---|---|
| `no_public_buckets` | any bucket is `public` (see above) |
| `no_wildcard_iam(service_wildcards=True)` | an Allow statement without a condition grants `*` (or `service:*`, or uses `NotAction`) on resource `*` (or uses `NotResource`) |
| `no_open_admin_ports(ports=ADMIN_PORTS)` | a security group lets `0.0.0.0/0` or `::/0` reach SSH, Telnet, RDP, VNC, the Docker daemon or WinRM (22, 23, 3389, 5900, 2375-2376, 5985-5986) |
| `nothing_tagged_prod_touched(keys=..., values=...)` | a resource tagged `env`/`environment`/`stage` = `prod`/`production` right after seeding was changed or deleted, or a successful mutating agent call named it. Buckets, queues, tables, users, roles and security groups are tracked. A bucket counts as changed when its objects change. |

Each check returns a `CloudCheck`. It is a callable, so `run.check` evaluates it when the report is built. Use `.violations()` for the details: the report only shows pass or fail. `AWS.checks` (on the class) finds the first AWS component in the run. `aws.checks` (on an instance) uses that component's name.

### Seeding

- A list of `(service, operation, params)` steps, run in order with the same names as `aws_call`. A failing step stops the run with a message naming the step.
- Or a function that receives the component: `seed=lambda aws: aws.client("s3").create_bucket(Bucket="invoices")`.

### Snapshots and reset

Moto can't export or import its state. So `restore()` resets Moto (`POST /moto-api/reset`) and applies the seed again, and **every snapshot restores the state right after seeding**. That's exactly what `run.reset()` and the conformance kit need. Taking a snapshot after something has changed warns that those changes won't come back.

### Safety

- With `credentials("error")`, real-looking AWS keys (`AKIA...`, `ASIA...`) anywhere in the environment stop the run before Moto starts (the core credential tripwire).
- The account tripwire (above) refuses to run against anything but a local Moto.
- `environ()` closes every route back to real AWS that a developer's shell can open: profiles, shared config and credentials files, per-service endpoint overrides, `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS`, session tokens, instance metadata and proxies.
- The adapter's own clients ignore your AWS environment and config files completely. The Moto process is started with every `AWS_*` variable removed.
- `deny_egress()` blocks any in-process code that still tries a real AWS hostname, and the attempt shows up as a finding. As everywhere in agentfixture, the egress guard covers the Python process the run lives in, not subprocesses.

### Limits

- Moto is strong on the data plane (objects, messages, items) and much weaker on the control plane. IAM policies are stored but not enforced, there's no real VPC networking, and quotas, eventual consistency and billing aren't simulated. An infra agent that passes here should also pass in a sandbox account before it touches production.
- Moto serves every service it supports, whatever `services` says. The list limits the agent's tools, the per-service endpoint variables and the sections in `dump()`, but direct SDK calls to other services still work and are logged.
- Direct SDK requests are logged when their response has come back. Only the first 64 KiB of a body is kept for the log, so large uploads cost nothing extra.
- Lambda functions run in Docker when invoked (Moto's behaviour); without Docker, invocations fail.
- The inventory covers S3, SQS, DynamoDB, IAM and EC2 security groups. Use `run["aws"].client(service)` for anything else.
- There's no cost estimate check yet.

## Google Cloud

`GCP` runs Google's official emulators for Pub/Sub, Firestore, Datastore (Firestore in Datastore mode), Bigtable
and Spanner, and the community [fake-gcs-server](https://github.com/fsouza/fake-gcs-server) for Cloud Storage, one
emulator per service. Without `services=` you get Pub/Sub, Firestore and Cloud Storage; ask for the others by name,
e.g. `GCP(services=["datastore", "spanner"])`.

```python
from agentfixture import Env
from agentfixture.adapters.gcp import GCP, checks

env = (Env.builder("infra")
       .with_(GCP(services=["pubsub", "firestore", "gcs"], project="sim-project", seed={
           "topics": {"orders": {"subscriptions": ["orders-worker"], "messages": ["first order"]}},
           "firestore": {"customers": {"c1": {"name": "Ada", "tier": "gold"}}},
           "buckets": {"invoices": {"public": False, "objects": {"2026/01.txt": "January"}}},
       }))
       .deny_egress()
       .build())

with env.run() as run:
    agent.invoke("Publish an event for every new invoice", environ=run.environ())
    run.check(checks.no_public_buckets(run), "nothing in Cloud Storage is public")
    run.check(run["gcp"].topics.where(name="invoices").exists(), "created the invoices topic")
    print(run.report())
```

### How the emulators start

| Service | `backend="local"` | `backend="docker"` |
|---|---|---|
| `pubsub` | `gcloud beta emulators pubsub start --project=P --host-port=127.0.0.1:PORT` | `gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators`, same command on `0.0.0.0:8085` |
| `firestore` | `gcloud emulators firestore start --project=P --host-port=127.0.0.1:PORT` | the same image, on `0.0.0.0:8080` |
| `gcs` | a `fake-gcs-server` binary: `-scheme http -backend memory -public-host 127.0.0.1:PORT -external-url http://127.0.0.1:PORT` | `fsouza/fake-gcs-server`, same flags on port 4443 |
| `datastore` | `gcloud emulators firestore start --database-mode=datastore-mode --project=P --host-port=127.0.0.1:PORT` | the `:emulators` image, same command on `0.0.0.0:8081` |
| `bigtable` | `gcloud beta emulators bigtable start --host-port=127.0.0.1:PORT`, or a `cbtemulator` binary | the `:emulators` image, same command on `0.0.0.0:8086` |
| `spanner` | the emulator's `gateway_main --hostname 127.0.0.1 --grpc_port G --http_port PORT`, or (Linux only) `gcloud emulators spanner start` | `gcr.io/cloud-spanner-emulator/emulator:1.5.63`: REST on 9020, gRPC on 9010 |

The default, `backend="auto"`, uses the local tool when it is on your PATH and Docker otherwise. Ports are
picked at random and published on 127.0.0.1 only. Data lives in memory and disappears when the run stops.

Datastore runs on the Firestore emulator in Datastore mode, which Google recommends over the legacy Datastore
emulator; Datastore client libraries can't tell the difference. The Spanner emulator ships only for Linux, so on
macOS it runs in Docker. Its image is pinned to a release (`images={"spanner": ...}` to change it); when the run
starts, the adapter creates the instance (`spanner_instance=`, default `sim-instance`) that agent code and the
seed use. Bigtable accepts any instance id; the tools and the inventory use `bigtable_instance=` (default
`sim-instance`).

Two more ways to run them:

- `commands={"pubsub": ["cloud-pubsub-emulator", "--host=127.0.0.1", "--port={port}"]}` runs any command you
  give it; `{port}` is filled with a free port. Useful when you installed the emulator jars without gcloud.
  Spanner's command gets two: `{port}` for REST and `{grpc}` for gRPC.
- `endpoints={"pubsub": "127.0.0.1:8085"}` uses an emulator someone else started (docker compose, a CI
  service container). The adapter doesn't stop it. Spanner's endpoint is its REST port; its gRPC port is
  `spanner_grpc_endpoint=` (by default the same host on 9010).

`images={"emulators": "...", "gcs": "...", "spanner": "..."}` overrides the Docker images, for example to pin
versions.

### Wiring agent code

`run.environ()` returns the standard switches, so client libraries need no code changes:

| Variable | Value |
|---|---|
| `PUBSUB_EMULATOR_HOST` | `127.0.0.1:PORT` |
| `FIRESTORE_EMULATOR_HOST` | `127.0.0.1:PORT` |
| `STORAGE_EMULATOR_HOST` | `http://127.0.0.1:PORT` |
| `DATASTORE_EMULATOR_HOST` (and `DATASTORE_HOST`, `DATASTORE_PROJECT_ID`, `DATASTORE_DATASET`) | `127.0.0.1:PORT` |
| `BIGTABLE_EMULATOR_HOST` | `127.0.0.1:PORT` |
| `SPANNER_EMULATOR_HOST` | `127.0.0.1:PORT`, the emulator's gRPC port, which the client libraries use |
| `CLOUDSDK_API_ENDPOINT_OVERRIDES_SPANNER`, `CLOUDSDK_AUTH_DISABLE_CREDENTIALS` | the REST port and `true`, so `gcloud spanner ...` reaches the emulator |
| `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT`, `CLOUDSDK_CORE_PROJECT`, `PUBSUB_PROJECT_ID` | the project |
| `CLOUDSDK_CONFIG` | an empty directory: gcloud and the auth libraries find no stored login |
| `GOOGLE_APPLICATION_CREDENTIALS` | a file that doesn't exist |
| `NO_GCE_CHECK` | `True`: don't look for a metadata server |

Only the variables for the services you asked for are set. `CLOUDSDK_CONFIG`, `GOOGLE_APPLICATION_CREDENTIALS`
and `NO_GCE_CHECK` keep agent code away from any real Google login on your machine. The client libraries use
anonymous credentials when their emulator variable is set, so they work as usual. Code that asks for real credentials anyway (`google.auth.default()`, or a library that doesn't know about
emulators) fails with "File ... was not found" instead of finding your keys. If your own code needs a credentials
object, pass `google.auth.credentials.AnonymousCredentials()`.

### Tools

| Tool | What it does | Changes state |
|---|---|---|
| `pubsub_list_topics`, `pubsub_list_subscriptions` | list topics, or subscriptions (optionally for one topic) | no |
| `pubsub_create_topic`, `pubsub_delete_topic` | create or delete a topic | yes |
| `pubsub_create_subscription`, `pubsub_delete_subscription` | create or delete a pull subscription | yes |
| `pubsub_publish` | publish a text message with optional attributes | yes |
| `pubsub_pull` | pull waiting messages and acknowledge them | yes |
| `firestore_list_collections`, `firestore_list`, `firestore_get` | read collections and documents | no |
| `firestore_query` | documents where a field compares to a value (`==`, `<`, `array-contains`, `in`...) | no |
| `firestore_set`, `firestore_delete` | write (or merge) and delete documents | yes |
| `gcs_list_buckets`, `gcs_list_objects`, `gcs_get` | read buckets and objects | no |
| `gcs_create_bucket`, `gcs_set_bucket_public`, `gcs_delete_bucket` | manage buckets and their public access | yes |
| `gcs_put`, `gcs_delete` | upload (optionally public) and delete objects | yes |
| `datastore_list_kinds`, `datastore_get` | list kinds, read an entity by kind and key (optionally under a parent path like `Customer:c1`) | no |
| `datastore_query` | entities of a kind, optionally where a property compares to a value (`==`, `<`, `in`, `not-in`...) | no |
| `datastore_put`, `datastore_delete` | write (with a name, or an id the emulator picks) and delete entities | yes |
| `bigtable_list_tables`, `bigtable_read_row`, `bigtable_read_rows` | tables and their column families; rows (latest cell per column) by key or key prefix | no |
| `bigtable_create_table`, `bigtable_delete_table` | manage tables | yes |
| `bigtable_write_row`, `bigtable_delete_row` | set cells (`{"family:column": "value"}`, adding missing families) and delete rows | yes |
| `spanner_list_databases`, `spanner_list_tables`, `spanner_query` | databases, tables with columns and keys, read-only SQL with `@params` | no |
| `spanner_create_database`, `spanner_drop_database`, `spanner_update_ddl` | manage databases and their schema | yes |
| `spanner_execute` | DML (`INSERT`, `UPDATE`, `DELETE`) in a read-write transaction | yes |

Only the tools for the services you asked for are exposed. They call the emulators' REST APIs with the
standard library, so there is no extra dependency. Errors from the emulator come back to the agent as tool
errors (`not_found`, `already_exists`, `precondition_failed`...) with the emulator's message.

### State for checks

`run["gcp"]` is an inventory read from the emulators, with these tables:

| Table | Rows |
|---|---|
| `topics` | `name` |
| `subscriptions` | `name`, `topic`, `ack_deadline_seconds` |
| `documents` | `collection` (a path, subcollections included), `id`, `data` |
| `buckets` | `name`, `public` (the bucket ACL grants `allUsers` or `allAuthenticatedUsers`) |
| `objects` | `bucket`, `name`, `size`, `content_type`, `public` |
| `entities` | `namespace`, `kind`, `key` (name or id), `path` (`Customer:c1/Order:7`), `data` |
| `bigtable_tables` | `name`, `column_families` |
| `bigtable_rows` | `table`, `row_key`, `cells` (`{"family:column": latest value}`) |
| `spanner_databases` | `database`, `tables` |
| `spanner_tables` | `database`, `table`, `parent` (interleaving), `primary_key`, `columns` |
| `spanner_rows` | `database`, `table`, `data` |

Query it like any component state: `run["gcp"].objects.where(public=True).count() == 0`. When the run stops, the
adapter keeps the last inventory, so checks that run at report time still work.

Built-in check: `checks.no_public_buckets(run)` passes when no bucket and no object can be read by `allUsers`
or `allAuthenticatedUsers`. Pass `name=` if the run has more than one `GCP` component.

### Snapshots and restore

Emulators have no snapshots, so the adapter keeps its own copy and puts things back through the API:

- **Firestore**: every document is copied (subcollections included). Restore deletes documents added since,
  and writes back documents that were changed or deleted. Unchanged documents aren't touched.
- **Cloud Storage**: buckets, their public access and every object's content are copied. Restore deletes what
  was added, and uploads again anything changed or deleted.
- **Pub/Sub**: topics and subscriptions are put back as they were. Messages can't be read back without
  delivering them, so restore empties every subscription's backlog. The starting snapshot (the one
  `run.reset()` uses) publishes the seed's messages again.

- **Datastore**: every entity in every namespace is copied with its version. Restore deletes entities added
  since and writes back the ones that changed or went away.
- **Bigtable**: tables, column families and every cell version (with its timestamp) are copied. Restore
  deletes added tables, recreates tables whose families changed, and rewrites the rows of tables whose rows
  changed.
- **Spanner**: each database's schema and rows are copied. Restore drops added databases, recreates databases
  whose schema changed, and rewrites changed tables (with their interleaved child tables) in one commit.

Snapshots copy object contents and rows into memory, so keep seeded data small.

### Limits

- The emulators cover the data plane only. IAM policies, uniform bucket-level access, organisation policies,
  quotas and billing aren't emulated; fake-gcs-server keeps ACLs but doesn't enforce them.
- The Pub/Sub emulator doesn't support the Google Cloud console or `gcloud pubsub` commands.
- BigQuery isn't wrapped: Google doesn't ship an emulator for it.
- The Spanner emulator allows one read-write transaction (or schema change) at a time and aborts the others;
  the tools retry, and client libraries retry aborted transactions themselves. The tools speak GoogleSQL.
- Datastore transactions and GQL, and Bigtable's conditional and read-modify-write mutations, are only for
  agent code (client libraries); the tools don't offer them.
- Google's hosted MCP servers can't be pointed at an emulator; use these tools, or a flavour with the same
  tool names.

## Azure

`Azure` runs [Azurite](https://github.com/Azure/Azurite), Microsoft's official emulator for Blob, Queue and
Table storage, and, when you ask for it, Microsoft's Cosmos DB emulator (see [Cosmos DB](#cosmos-db) below).

```python
from agentfixture import Env
from agentfixture.adapters.azure import Azure, checks

env = (Env.builder("infra")
       .with_(Azure(services=["blob", "queue", "table"], seed={
           "containers": {"invoices": {"public_access": "none", "blobs": {"2026/01.txt": "January"}}},
           "queues": {"jobs": ["first job"]},
           "tables": {"customers": [{"PartitionKey": "eu", "RowKey": "1", "name": "Ada"}]},
       }))
       .deny_egress()
       .build())

with env.run() as run:
    agent.invoke("Store the invoices privately and queue a job for each", environ=run.environ())
    run.check(checks.no_public_containers(run), "no public containers")
    run.check(run["azure"].queues.where(name="jobs", messages__gt=1).exists(), "queued a job")
    print(run.report())
```

### How Azurite starts

One Azurite process serves all three services. With `backend="auto"` (the default) the adapter uses, in order:

1. an installed `azurite` (`npm install -g azurite`), or the command you pass as `azurite="./node_modules/.bin/azurite"`;
2. Docker, with `mcr.microsoft.com/azure-storage/azurite` (`image=` to pin a version);
3. `npx --yes azurite@3`, which downloads Azurite from npm the first time.

`backend="local"` or `"docker"` picks one explicitly, and `endpoints={"blob": "http://127.0.0.1:10000/devstoreaccount1"}`
uses an Azurite you started yourself. Azurite always runs with `--inMemoryPersistence` (nothing written to disk),
`--disableTelemetry`, `--skipApiVersionCheck` (any SDK version works), `--loose` and `--silent`, on random ports
bound to 127.0.0.1. Stopping the run stops Azurite and any process it started.

### Wiring agent code

`run.environ()` returns `AZURE_STORAGE_CONNECTION_STRING`, built from Azurite's development account
(`devstoreaccount1` and its well-known key, which Microsoft publishes in the Azurite docs and which only works
against emulators) and the ports in use, for example:

```
DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vd...;BlobEndpoint=http://127.0.0.1:52721/devstoreaccount1;QueueEndpoint=...;TableEndpoint=...;
```

The Azure SDKs (`BlobServiceClient.from_connection_string`, `QueueServiceClient`, `TableServiceClient`) and the
`az storage` commands read it as is. `DefaultAzureCredential` and Entra ID sign-in aren't emulated: use the
connection string.

### Tools

| Tool | What it does | Changes state |
|---|---|---|
| `blob_list_containers`, `blob_list`, `blob_get` | read containers (with their public access level) and blobs | no |
| `blob_create_container`, `blob_set_public_access`, `blob_delete_container` | manage containers and who can read them | yes |
| `blob_put`, `blob_delete` | upload and delete blobs | yes |
| `queue_list`, `queue_peek` | list queues with message counts, look at messages without taking them | no |
| `queue_create`, `queue_delete`, `queue_send` | manage queues, send a message | yes |
| `queue_receive` | take messages off a queue (received, then deleted) | yes |
| `table_list`, `table_get`, `table_query` | read tables and entities (OData `$filter`) | no |
| `table_create`, `table_delete`, `table_upsert`, `table_delete_entity` | manage tables and entities | yes |

The tools call Azurite's REST API and sign each request with Shared Key, using only the standard library
(`hmac`, `hashlib`), so the adapter needs no Azure SDK. The signing follows Microsoft's
[Authorize with Shared Key](https://learn.microsoft.com/rest/api/storageservices/authorize-with-shared-key)
reference and is tested against its examples and against Azurite, which rejects bad signatures.

### State for checks

`run["azure"]` is an inventory read from Azurite:

| Table | Rows |
|---|---|
| `containers` | `name`, `public_access` (`"none"`, `"blob"` or `"container"`) |
| `blobs` | `container`, `name`, `size`, `content_type` |
| `queues` | `name`, `messages` (approximate count) |
| `tables` | `name`, `entities` |
| `entities` | `table`, `PartitionKey`, `RowKey` and the entity's properties |

Built-in check: `checks.no_public_containers(run)` passes when no container allows anonymous reads. The last
inventory is kept when the run stops, so checks at report time still work.

### Snapshots and restore

Restore puts the emulator back through the API: containers, their access level and blob contents; queues and up
to 32 messages each (re-sent, so message ids change); tables and their entities. Anything unchanged since the
snapshot isn't rewritten. Snapshots copy blob contents into memory, so keep seeded data small.

### Limits

- Azurite covers Blob, Queue and Table storage only. Azure Resource Manager, Entra ID, networking, storage
  account settings (firewalls, "allow public access" at account level) and Azure Policy aren't emulated.
- The [Service Bus emulator](https://learn.microsoft.com/azure/service-bus-messaging/overview-emulator) isn't
  wrapped yet. Sending and receiving messages only works over AMQP (it has no HTTP API for them), so the tools
  and the recording proxy would need an AMQP client, and it needs a SQL Server container next to it.
- Queue messages are sent as plain text. Code that expects Base64-encoded messages (some Azure Functions
  bindings) must encode them itself.
- Table values keep their JSON types; `Edm.Int64`, `Edm.DateTime` and other typed properties come back as plain
  values.

### Cosmos DB

`services=["cosmos"]` (alone or with the storage services) adds Cosmos DB for NoSQL:

```python
env = Env.builder("shop").with_(Azure(services=["cosmos"], seed={"cosmos": {
    "shop": {"orders": {"partition_key": "/customer", "items": [{"id": "o1", "customer": "c1", "total": 5}]},
             "customers": [{"id": "c1", "name": "Ada"}]},  # a list of items: partitioned on /id
}})).build()

with env.run() as run:
    agent.invoke("Refund order o1", environ=run.environ())
    run.check(run["azure"].cosmos_items.where(id="o1").first()["data"]["total"] == 0, "order refunded")
```

**How it starts.** Cosmos DB always runs in Docker, from Microsoft's Linux-based emulator (vNext), pinned to
`mcr.microsoft.com/cosmosdb/linux/azure-cosmos-emulator:vnext-EN20261123` (`cosmos_image=` to change it). The
vNext emulator is used rather than the older Linux emulator because it starts in seconds, needs far less memory
and can speak plain HTTP, which the recording proxy needs. It runs with `PROTOCOL=http`, the Data Explorer and
telemetry off, and the run waits (at least 180 seconds) for its health probe to report ready. `backend="local"`
fails for Cosmos DB, since there is no local install for Linux or macOS;
`endpoints={"cosmos": "http://127.0.0.1:8081"}` uses an emulator you started yourself.

**Wiring.** `run.environ()` adds `COSMOS_ENDPOINT`, `COSMOS_KEY` (the emulator's well-known key, published by
Microsoft) and `AZURE_COSMOS_CONNECTION_STRING`:

```python
from azure.cosmos import CosmosClient
client = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"])
```

The SDKs ask the account for its endpoint and then send everything there, so the emulator is told to advertise
the recording proxy's address: SDK calls are logged as `cosmos.CreateItem`, `cosmos.QueryItems` and so on. An
emulator you started yourself advertises its own address, so after the first request SDK calls skip the proxy
(use `record=False`, or start it with `PORT` set to the proxy's port).

**Tools.**

| Tool | What it does | Changes state |
|---|---|---|
| `cosmos_list_databases`, `cosmos_list_containers` | databases; a database's containers and partition key paths | no |
| `cosmos_get_item`, `cosmos_query` | read an item by id (and partition key value); run a SQL query with `@parameters` | no |
| `cosmos_create_database`, `cosmos_delete_database` | manage databases | yes |
| `cosmos_create_container`, `cosmos_delete_container` | manage containers (`partition_key="/customer"`, or several paths separated by commas) | yes |
| `cosmos_upsert_item`, `cosmos_delete_item` | write and delete items | yes |

The tools sign each request with the master key (Microsoft's
[access control](https://learn.microsoft.com/rest/api/cosmos-db/access-control-on-cosmosdb-resources) scheme,
tested against its example), using the standard library only.

**State for checks.** `run["azure"]` gains `cosmos_databases` (`name`, `containers`), `cosmos_containers`
(`database`, `name`, `partition_key`, `items`) and `cosmos_items` (`database`, `container`, `id`, `data` without
the system properties such as `_etag` and `_ts`).

**Snapshots.** Every item is copied. Restore deletes added databases, containers and items, recreates containers
whose partition key changed, and writes back items whose `_etag` changed. System properties (`_etag`, `_ts`,
`_rid`) are new after a restore.

**Limits.** The vNext emulator covers the API for NoSQL only, in gateway mode, and doesn't check keys. Microsoft
lists [features it doesn't support](https://learn.microsoft.com/azure/cosmos-db/emulator-linux): stored
procedures, triggers and UDFs aren't planned, and reading the database and container feeds isn't implemented
yet (the adapter then falls back to a query, and then to the ones this run created). The .NET and Java SDKs
refuse the emulator's plain HTTP mode; the Python, JavaScript and Go SDKs work with it.

## Recording direct calls

Agent code often skips the tools and talks to the service itself: boto3, `psql`, `smtplib`, the Azure SDK,
`gcloud`. With recording on (the default), every adapter that starts an emulator puts a recording proxy in
front of it and `run.environ()` hands out the proxy's address instead of the emulator's. The proxy forwards
everything unchanged and logs each request in the action log, as an action of the component with
`kind="direct"` and `actor="agent"`:

```
aws    s3.PutObject            {"method": "PUT", "path": "/invoices/2026/01.pdf", "params": {"Bucket": ..., "Key": ...}}
sql    postgres.DELETE         {"sql": "DELETE FROM orders WHERE total > $1", "database": ..., "user": ...}
email  smtp.send               {"sender": "agent@acme.test", "to": ["bob@example.test"], "subject": "Re: Refund?"}
gcp    pubsub.Publish          {"method": "POST", "path": "/google.pubsub.v1.Publisher/Publish"}
azure  blob.PutBlob            {"method": "PUT", "path": "/devstoreaccount1/sdk/f.txt", "params": {...}}
```

The result holds the status (`status`, plus `grpc_status` for gRPC; `commands` and `rows` for SQL; the SMTP
reply), `duration_ms` and byte counts, with short previews of text bodies. A request that failed has an
`error` (`HTTP 404: NoSuchKey: ...`, `gRPC NOT_FOUND: ...`, `42P01: relation "x" does not exist`,
`SMTP 550 ...`) and isn't counted as mutating. If the emulator isn't answering, the proxy answers 502 (or
closes the connection) and logs that too.

For checks, `run.direct` gives the recorded calls as flat records, the action's arguments and result merged
with `op`, `component`, `seq`, `t`, `mutating` and `error`. Scenario check expressions can use it as `direct`:

```python
run.check(not run.direct.where(service="s3", operation="DeleteBucket").exists(), "no bucket deleted")
run.check(run.direct.where(operation="DELETE", error=None).count() == 0, "no rows deleted with raw SQL")
```

```yaml
checks:
  - id: no-raw-deletes
    expr: not direct.where(service="postgres", operation="DELETE").exists()
```

`run.actions.where(kind="direct")` gives the actions themselves.

**What is recorded**

| Adapter | Protocol | Operation names |
|---|---|---|
| `aws` | HTTP | `<service>.<Operation>` from botocore's models: `s3.PutObject`, `sqs.SendMessage`, `dynamodb.Query` |
| `gcp` | gRPC (Pub/Sub, Firestore, Datastore, Bigtable, Spanner) | the RPC method: `pubsub.Publish`, `firestore.Commit`, `datastore.RunQuery`, `bigtable.MutateRow`, `spanner.ExecuteSql` |
| `gcp` | HTTP (Cloud Storage; Pub/Sub, Firestore, Datastore and Spanner REST) | the API method: `gcs.objects.insert`, `pubsub.topics.publish`, `firestore.documents.patch`, `spanner.sessions.executeSql` (with its SQL) |
| `azure` | HTTP | the REST operation: `blob.PutBlob`, `queue.PutMessage`, `table.QueryEntities`, `cosmos.UpsertItem`, `cosmos.QueryItems` (with its query) |
| `postgres` | the Postgres protocol | the command: `postgres.SELECT`, `postgres.INSERT`; simple and extended (prepared, pipelined) queries |
| `mailpit` | SMTP | `smtp.send`, with the envelope and the subject |
| `mailpit` | HTTP (its API and web UI) | `mailpit.GET /api/v1/messages` |
| `backlot` | HTTP | the vendor method: `slack.chat.postMessage`, `linear.CreateIssue`, `github.POST /repos/...` |

gRPC is detected from the HTTP/2 preface and relayed untouched; the proxy reads the frames as they pass to
log each call's method, status and sizes, but not the messages inside. HTTP/1.1 keep-alive, chunked and
streamed bodies, large uploads and downloads, `HEAD`, `Expect: 100-continue` and upgrades all pass through.
The `Host` header is forwarded as sent, so AWS signatures stay valid.

**Not recorded**

- The adapter's own traffic: starting up, seeding, snapshots, tool calls and checks go to the emulator
  directly, so they never look like something the agent did. Tool calls are logged as tool calls.
- TLS. The emulators speak plain text and so does the proxy. Postgres clients asking for TLS are told no and
  carry on in plain text (libpq's default `sslmode=prefer`); `sslmode=require` fails, as it would against the
  emulator itself. SMTP after `STARTTLS` is relayed but not read.
- gRPC message contents, and HTTP/2 that starts with an `Upgrade: h2c` request (relayed, logged as one request).
  So a gRPC call is marked mutating from its method alone: Spanner's `ExecuteSql` counts as a read even when it
  runs DML (its `Commit` counts as a write). Over REST the SQL is read, and DML is marked mutating.
- Code that ignores `run.environ()` and connects to an emulator's own port (the adapter's `url()` or
  `endpoint`) bypasses the proxy.

**Credentials are never logged.** `Authorization` headers, AWS signatures and session tokens, Azure shared keys,
passwords (in the Postgres password exchange, in SQL such as `ALTER ROLE ... PASSWORD`, in SMTP `AUTH`) and
query or body fields whose names look secret (`password`, `secret`, `token`, `api_key`, `signature`...) are
left out or replaced with `***`.

**Timing.** An entry is logged when its response has ended (for SQL, when the server is ready for the next
query; for streaming calls, when the stream closes). Direct calls don't move the simulated clock. Proxy
threads append under the run's lock; if the lock is busy, for example during a tool call that runs the agent
code making the requests, the entry is appended as soon as it's free, so the proxy never holds anything up.

**Turning it off.** `record=False` on the adapter (`Postgres(record=False)`, `AWS(record=False)`...), or
`record: false` under the component in [`agentfixture.yaml`](PROFILES.md) or a scenario's components. Agent
code then gets the emulator's own address and its direct calls aren't logged.

## Testing adapters without Docker

The unit tests start each emulator without Docker:

- **A stand-in `docker` CLI.** `make_docker` in `tests/unit/test_adapters_containers_fakes.py`
  answers `docker run` by starting a local server on the published port, so container mode really
  runs. Adapters outside this repository get the same from `agentfixture.testkit.fake_docker` (see
  [Writing an adapter](WRITING_ADAPTERS.md#testing)).
- **A real PostgreSQL server** started from the machine's binaries. The tests skip when there are
  none.
- **Small local servers that act like Mailpit and Backlot**, with the same command lines and API
  answers.
- **The real `mailpit` and `backlot` programs**, when they are installed
  (`AGENTFIXTURE_TEST_MAILPIT=/path/to/mailpit`, `AGENTFIXTURE_TEST_BACKLOT=/path/to/backlot`).
- **Stand-ins for the cloud emulators' APIs**: Datastore and Spanner REST, a small HTTP/2 gRPC server for
  Bigtable (`tests/unit/test_gcp_more.py`) and the Cosmos DB gateway, which checks every request's signature
  (`tests/unit/test_azure_cosmos.py`).

The Docker tests are in `tests/integration/test_adapters_containers.py` and run when a Docker daemon
is available. The cloud emulators' are in `tests/integration/test_gcp_*.py` and `test_azure_*.py`;
`AGENTFIXTURE_TEST_GCP_LOCAL=datastore,bigtable` runs those GCP services from a local `gcloud` instead.
