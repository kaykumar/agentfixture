# Adapters

Adapters are components that wrap an existing emulator instead of simulating a service themselves. Each one
starts its emulator when the run starts, points agent code at it through `run.environ()`, gives agents a small
set of tools (so it works over MCP without SDK code), and stops the emulator when the run stops. Their mode is
`"emulator"`, and reports say so.

## Google Cloud

`GCP` runs Google's official Pub/Sub and Firestore emulators and the community
[fake-gcs-server](https://github.com/fsouza/fake-gcs-server) for Cloud Storage, one emulator per service.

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

The default, `backend="auto"`, uses the local tool when it is on your PATH and Docker otherwise. Ports are
picked at random and published on 127.0.0.1 only. Data lives in memory and disappears when the run stops.

Two more ways to run them:

- `commands={"pubsub": ["cloud-pubsub-emulator", "--host=127.0.0.1", "--port={port}"]}` runs any command you
  give it; `{port}` is filled with a free port. Useful when you installed the emulator jars without gcloud.
- `endpoints={"pubsub": "127.0.0.1:8085"}` uses an emulator someone else started (docker compose, a CI
  service container). The adapter doesn't stop it.

`images={"emulators": "...", "gcs": "..."}` overrides the Docker images, for example to pin versions.

### Wiring agent code

`run.environ()` returns the standard switches, so client libraries need no code changes:

| Variable | Value |
|---|---|
| `PUBSUB_EMULATOR_HOST` | `127.0.0.1:PORT` |
| `FIRESTORE_EMULATOR_HOST` | `127.0.0.1:PORT` |
| `STORAGE_EMULATOR_HOST` | `http://127.0.0.1:PORT` |
| `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT`, `CLOUDSDK_CORE_PROJECT`, `PUBSUB_PROJECT_ID` | the project |
| `CLOUDSDK_CONFIG` | an empty directory: gcloud and the auth libraries find no stored login |
| `GOOGLE_APPLICATION_CREDENTIALS` | a file that doesn't exist |
| `NO_GCE_CHECK` | `True`: don't look for a metadata server |

The last three keep agent code away from any real Google login on your machine. The Pub/Sub, Firestore and
Cloud Storage client libraries use anonymous credentials when their emulator variable is set, so they work as
usual. Code that asks for real credentials anyway (`google.auth.default()`, or a library that doesn't know about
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

Snapshots copy object contents into memory, so keep seeded data small.

### Limits

- The emulators cover the data plane only. IAM policies, uniform bucket-level access, organisation policies,
  quotas and billing aren't emulated; fake-gcs-server keeps ACLs but doesn't enforce them.
- The Pub/Sub emulator doesn't support the Google Cloud console or `gcloud pubsub` commands.
- Datastore, Bigtable and Spanner emulators (also in the `:emulators` image) and BigQuery aren't wrapped yet.
- Google's hosted MCP servers can't be pointed at an emulator; use these tools, or a flavour with the same
  tool names.

## Azure

`Azure` runs [Azurite](https://github.com/Azure/Azurite), Microsoft's official emulator for Blob, Queue and
Table storage.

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
- Queue messages are sent as plain text. Code that expects Base64-encoded messages (some Azure Functions
  bindings) must encode them itself.
- Table values keep their JSON types; `Edm.Int64`, `Edm.DateTime` and other typed properties come back as plain
  values.

Next steps: the [Cosmos DB emulator](https://learn.microsoft.com/azure/cosmos-db/emulator) and the
[Service Bus emulator](https://learn.microsoft.com/azure/service-bus-messaging/overview-emulator) both run in
Docker. The Service Bus emulator needs a SQL Edge container next to it and the Cosmos DB Linux emulator is
heavy (several GB of memory, HTTPS with its own certificate), so they are planned as separate components rather
than services of `Azure`.
