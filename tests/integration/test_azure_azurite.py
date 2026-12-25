"""The Azure adapter against a real Azurite. Opt-in: it runs when an ``azurite`` binary is found
(``AGENTFIXTURE_AZURITE=/path/to/azurite`` or on PATH), or with ``AGENTFIXTURE_TEST_AZURITE=1``, which also
allows Docker or ``npx --yes azurite@3`` (a download from npm the first time).
"""

import os
import shutil
import subprocess
import sys

import pytest

from agentfixture import Env
from agentfixture.adapters.azure import Azure, checks
from agentfixture.testkit import conformance

AZURITE = os.environ.get("AGENTFIXTURE_AZURITE") or shutil.which("azurite")
pytestmark = pytest.mark.skipif(not AZURITE and os.environ.get("AGENTFIXTURE_TEST_AZURITE") != "1",
                                reason="needs Azurite: set AGENTFIXTURE_AZURITE or AGENTFIXTURE_TEST_AZURITE=1")

SEED = {"containers": {"invoices": {"blobs": {"2026/01.txt": "January"}}},
        "queues": {"jobs": ["first", "second"]},
        "tables": {"customers": [{"PartitionKey": "eu", "RowKey": "1", "name": "Ada", "age": 36}]}}


def azure(**kw):
    return Azure(azurite=AZURITE, **kw) if AZURITE else Azure(**kw)


def test_tools_checks_and_reset_against_azurite():
    env = Env.builder("azurite").with_(azure(seed=SEED)).deny_egress().build()
    with env.run() as run:
        start = run["azure"].dump()
        run.call("azure_blob_create_container", {"name": "public-site", "public_access": "container"})
        run.call("azure_blob_put", {"container": "public-site", "name": "a b/index.html", "content": "<h1>hi</h1>",
                                    "content_type": "text/html"})
        assert run.call("azure_blob_get", {"container": "public-site", "name": "a b/index.html"})["content"] == "<h1>hi</h1>"
        assert checks.no_public_containers(run)() is False
        assert [m["text"] for m in run.call("azure_queue_receive", {"queue": "jobs", "max_messages": 5})] == [
            "first", "second"]
        run.call("azure_table_upsert", {"table": "customers", "partition_key": "eu", "row_key": "it's-2",
                                        "properties": {"name": "Bo"}})
        rows = run.call("azure_table_query", {"table": "customers", "filter": "PartitionKey eq 'eu'"})
        assert [r["RowKey"] for r in rows] == ["1", "it's-2"]
        assert run.call("azure_table_get", {"table": "customers", "partition_key": "eu", "row_key": "1"})["age"] == 36
        run.reset()  # also clears checks, so the check is added after it
        run.check(checks.no_public_containers(run), "no public containers")
        assert run["azure"].dump() == start
        assert [m["text"] for m in run.call("azure_queue_peek", {"queue": "jobs"})] == ["first", "second"]
        assert not run.blocked
    assert run.report().checks[0].status == "pass"


def test_conformance_against_azurite():
    assert conformance(azure(), examples=[
        ("blob_create_container", {"name": "conf-c"}), ("queue_create", {"name": "conf-q"}),
        ("table_create", {"name": "conft"}), ("blob_list_containers", {})]).ok


def test_azure_sdks_use_the_connection_string():
    pytest.importorskip("azure.storage.blob")
    pytest.importorskip("azure.storage.queue")
    pytest.importorskip("azure.data.tables")
    child = (
        "import os\n"
        "from azure.storage.blob import BlobServiceClient\n"
        "from azure.storage.queue import QueueServiceClient\n"
        "from azure.data.tables import TableServiceClient\n"
        "cs = os.environ['AZURE_STORAGE_CONNECTION_STRING']\n"
        "b = BlobServiceClient.from_connection_string(cs)\n"
        "b.create_container('sdk', public_access='blob')\n"
        "b.get_blob_client('sdk', 'f.txt').upload_blob(b'zz')\n"
        "QueueServiceClient.from_connection_string(cs).create_queue('sdk-q').send_message('m1')\n"
        "TableServiceClient.from_connection_string(cs).create_table('sdkt').create_entity("
        "{'PartitionKey': 'p', 'RowKey': 'r', 'v': 1})\n")
    with Env.builder("azurite").with_(azure()).build().run() as run:
        r = subprocess.run([sys.executable, "-c", child], env={**os.environ, **run.environ()}, capture_output=True,
                           text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        inv = run["azure"]
        assert inv.containers.where(name="sdk", public_access="blob").exists()
        assert inv.blobs.where(container="sdk", name="f.txt", size=2).exists()
        assert inv.queues.where(name="sdk-q", messages=1).exists()
        assert inv.entities.where(table="sdkt", v=1).exists()
        assert checks.no_public_containers(run)() is False
        ops = [(r["service"], r["operation"]) for r in run.direct]
        assert ops == [("blob", "CreateContainer"), ("blob", "PutBlob"), ("queue", "CreateQueue"),
                       ("queue", "PutMessage"), ("table", "CreateTable"), ("table", "InsertEntity")]
        assert run.direct.where(operation="PutBlob").first()["params"] == {"container": "sdk", "blob": "f.txt",
                                                                            "bytes": 2}
        assert "SharedKey" not in str([a.to_dict() for a in run.log])
