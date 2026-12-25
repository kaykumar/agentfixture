"""The Google Cloud adapter against the real emulators. Runs when Docker is available, or when
``AGENTFIXTURE_TEST_GCP_COMMANDS`` holds a JSON mapping of service to command (with ``{port}``), e.g.
``{"pubsub": ["cloud-pubsub-emulator", "--host=127.0.0.1", "--port={port}"], ...}``.
"""

import json
import os
import subprocess
import sys

import pytest

from agentfixture import Env
from agentfixture.adapters.gcp import GCP, checks
from agentfixture.adapters.runtime import docker_available
from agentfixture.testkit import conformance

COMMANDS = json.loads(os.environ.get("AGENTFIXTURE_TEST_GCP_COMMANDS") or "{}")
pytestmark = pytest.mark.skipif(not COMMANDS and not docker_available(),
                                reason="needs Docker or AGENTFIXTURE_TEST_GCP_COMMANDS")

SEED = {"topics": {"orders": {"subscriptions": ["orders-worker"], "messages": ["first"]}},
        "firestore": {"customers": {"c1": {"name": "Ada", "tier": "gold", "n": 3, "tags": ["a"]}}},
        "buckets": {"invoices": {"objects": {"2026/01.txt": "January"}}}}


def gcp(**kw):
    return GCP(commands=COMMANDS, **kw) if COMMANDS else GCP(backend="docker", **kw)


def test_tools_checks_and_reset_against_the_emulators():
    env = Env.builder("gcp").with_(gcp(seed=SEED)).deny_egress().build()
    with env.run() as run:
        start = run["gcp"].dump()
        assert [m["message"] for m in run.call("gcp_pubsub_pull", {"subscription": "orders-worker"})] == ["first"]
        run.call("gcp_pubsub_create_topic", {"name": "refunds"})
        run.call("gcp_firestore_set", {"collection": "customers", "doc_id": "c1", "data": {"tier": "silver"},
                                       "merge": True})
        assert run.call("gcp_firestore_query", {"collection": "customers", "field": "tier", "op": "==",
                                                "value": "silver"})[0]["data"]["name"] == "Ada"
        run.call("gcp_firestore_set", {"collection": "customers/c1/orders", "doc_id": "o1", "data": {"total": 3}})
        run.call("gcp_gcs_put", {"bucket": "invoices", "name": "a b.txt", "content": "hi", "public": True})
        assert run.call("gcp_gcs_get", {"bucket": "invoices", "name": "a b.txt"})["content"] == "hi"
        assert checks.no_public_buckets(run)() is False
        run.reset()  # also clears checks, so the check is added after it
        run.check(checks.no_public_buckets(run), "nothing public")
        assert run["gcp"].dump() == start
        assert [m["message"] for m in run.call("gcp_pubsub_pull", {"subscription": "orders-worker"})] == ["first"]
        assert not run.blocked
    assert run.report().checks[0].status == "pass"


def test_conformance_against_the_emulators():
    assert conformance(gcp(), examples=[
        ("pubsub_create_topic", {"name": "topic1"}), ("gcs_create_bucket", {"name": "bk1", "public": True}),
        ("firestore_set", {"collection": "c", "doc_id": "d", "data": {"a": 1}}), ("gcs_list_buckets", {})]).ok


def test_client_libraries_use_the_emulator_variables():
    for mod in ("google.cloud.pubsub_v1", "google.cloud.firestore", "google.cloud.storage"):
        pytest.importorskip(mod)
    child = (
        "import os, google.auth\n"
        "from google.cloud import pubsub_v1, firestore, storage\n"
        "p = os.environ['GOOGLE_CLOUD_PROJECT']\n"
        "pub = pubsub_v1.PublisherClient()\n"
        "t = pub.create_topic(name=f'projects/{p}/topics/sdk-topic')\n"
        "pubsub_v1.SubscriberClient().create_subscription(name=f'projects/{p}/subscriptions/sdk-sub', topic=t.name)\n"
        "pub.publish(t.name, b'from-sdk').result()\n"
        "firestore.Client().collection('sdk').document('d1').set({'a': 1})\n"
        "storage.Client().create_bucket('sdk-bucket').blob('x.txt').upload_from_string('data')\n"
        "try:\n"
        "    google.auth.default()\n"
        "    raise SystemExit('found real credentials')\n"
        "except google.auth.exceptions.DefaultCredentialsError:\n"
        "    pass\n")
    with Env.builder("gcp").with_(gcp()).build().run() as run:
        r = subprocess.run([sys.executable, "-c", child], env={**os.environ, **run.environ()}, capture_output=True,
                           text=True, timeout=180)
        assert r.returncode == 0, r.stderr[-2000:]
        assert run.call("gcp_pubsub_pull", {"subscription": "sdk-sub"})[0]["message"] == "from-sdk"
        inv = run["gcp"]
        assert inv.documents.where(collection="sdk", id="d1").first()["data"] == {"a": 1}
        assert inv.objects.where(bucket="sdk-bucket", name="x.txt", size=4).exists()
        # gRPC (Pub/Sub, Firestore) and REST (Cloud Storage) calls all went through the recording proxies
        ops = {(r["service"], r["operation"]) for r in run.direct}
        assert {("pubsub", "CreateTopic"), ("pubsub", "CreateSubscription"), ("pubsub", "Publish"),
                ("firestore", "Commit"), ("gcs", "buckets.insert"), ("gcs", "objects.insert")} <= ops
        publish = run.direct.where(operation="Publish").first()
        assert publish["protocol"] == "grpc" and publish["grpc_status"] == 0 and publish["mutating"]
        assert publish["path"] == "/google.pubsub.v1.Publisher/Publish"
        assert not run.direct.where(operation="Pull").exists()  # the gcp_pubsub_pull tool isn't a direct call
