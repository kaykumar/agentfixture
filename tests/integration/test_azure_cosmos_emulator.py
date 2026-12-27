"""The Azure adapter's Cosmos DB service against Microsoft's Linux-based emulator (vNext) in Docker.

Skipped without Docker, unless ``AGENTFIXTURE_TEST_COSMOS_ENDPOINT`` names an emulator you started yourself
(e.g. ``http://127.0.0.1:8081`` for ``docker run -p 8081:8081 -p 8080:8080 <image> --protocol http``).
"""

import os
import subprocess
import sys

import pytest

from agentfixture import Env
from agentfixture.adapters.azure import Azure
from agentfixture.adapters.runtime import docker_available

ENDPOINT = os.environ.get("AGENTFIXTURE_TEST_COSMOS_ENDPOINT", "")
pytestmark = pytest.mark.skipif(not ENDPOINT and not docker_available(),
                                reason="needs Docker or AGENTFIXTURE_TEST_COSMOS_ENDPOINT")

SEED = {"cosmos": {"shop": {"orders": {"partition_key": "/customer",
                                       "items": [{"id": "o1", "customer": "c1", "total": 5},
                                                 {"id": "o2", "customer": "c2", "total": 7}]},
                            "customers": [{"id": "c1", "name": "Ada"}]}}}


def cosmos(**kw) -> Azure:
    if ENDPOINT:
        return Azure(services=["cosmos"], endpoints={"cosmos": ENDPOINT}, **kw)
    # the first run pulls the image, and the emulator takes a while to start
    return Azure(services=["cosmos"], backend="docker", startup_timeout=300, **kw)


def test_tools_and_reset():
    with Env.builder("az").with_(cosmos(seed=SEED)).deny_egress().build().run() as run:
        start = run["azure"].dump()
        call = run.call
        assert call("azure_cosmos_list_databases") == ["shop"]
        assert {c["name"]: c["partition_key"] for c in call("azure_cosmos_list_containers", {"database": "shop"})} == {
            "orders": "/customer", "customers": "/id"}
        assert call("azure_cosmos_get_item", {"database": "shop", "container": "orders", "id": "o2",
                                              "partition_key": "c2"})["total"] == 7
        call("azure_cosmos_upsert_item", {"database": "shop", "container": "orders",
                                          "item": {"id": "o1", "customer": "c1", "total": 50}})
        call("azure_cosmos_upsert_item", {"database": "shop", "container": "orders",
                                          "item": {"id": "o3", "customer": "c3", "total": 1}})
        hits = call("azure_cosmos_query", {"database": "shop", "container": "orders",
                                           "query": "SELECT * FROM c WHERE c.total > @t", "parameters": {"t": 6}})
        assert sorted(h["id"] for h in hits) == ["o1", "o2"]
        call("azure_cosmos_delete_item", {"database": "shop", "container": "orders", "id": "o2"})
        call("azure_cosmos_create_container", {"database": "shop", "name": "extra", "partition_key": "/k"})
        run.reset()
        assert run["azure"].dump() == start
        assert not run.blocked


def test_client_library_is_recorded():
    pytest.importorskip("azure.cosmos")
    code = ("import os\n"
            "from azure.cosmos import CosmosClient, PartitionKey\n"
            "c = CosmosClient(os.environ['COSMOS_ENDPOINT'], os.environ['COSMOS_KEY'])\n"
            "db = c.create_database_if_not_exists('sdk')\n"
            "box = db.create_container_if_not_exists('items', PartitionKey('/pk'))\n"
            "box.upsert_item({'id': 'i1', 'pk': 'a', 'n': 1})\n"
            "assert box.read_item('i1', partition_key='a')['n'] == 1\n")
    with Env.builder("az").with_(cosmos()).build().run() as run:
        r = subprocess.run([sys.executable, "-c", code], env={**os.environ, **run.environ()}, capture_output=True,
                           text=True, timeout=300)
        assert r.returncode == 0, r.stderr[-3000:]
        assert run["azure"].cosmos_items.where(database="sdk", id="i1").first()["data"] == {"id": "i1", "pk": "a",
                                                                                            "n": 1}
        if not ENDPOINT:  # an emulator started by hand advertises its own address, so SDKs go there directly
            ops = {d["operation"] for d in run.direct}
            assert {"CreateDatabase", "CreateContainer", "UpsertItem", "ReadItem"} <= ops, ops
