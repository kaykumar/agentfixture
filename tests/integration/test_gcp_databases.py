"""The Google Cloud adapter's Datastore, Bigtable and Spanner services against the real emulators.

Runs in Docker when it's available. ``AGENTFIXTURE_TEST_GCP_LOCAL`` (a comma-separated list such as
``datastore,bigtable``) runs those services from local installs instead: ``gcloud`` with its emulator
components, ``cbtemulator``, or the Spanner emulator's ``gateway_main`` (Linux only).
"""

import os
import subprocess
import sys

import pytest

from agentfixture import Env
from agentfixture.adapters.gcp import GCP
from agentfixture.adapters.runtime import docker_available

LOCAL = {s.strip() for s in os.environ.get("AGENTFIXTURE_TEST_GCP_LOCAL", "").split(",") if s.strip()}


def gcp(service: str, **kw) -> GCP:
    if service in LOCAL:
        return GCP(services=[service], backend="local", **kw)
    if not docker_available():
        pytest.skip(f"needs Docker or AGENTFIXTURE_TEST_GCP_LOCAL={service}")
    # first runs pull the images; the Spanner emulator also starts its gRPC server before the REST gateway
    return GCP(services=[service], backend="docker", startup_timeout=300, **kw)


def sdk(run, code: str, *modules: str) -> None:
    for mod in modules:
        pytest.importorskip(mod)
    r = subprocess.run([sys.executable, "-c", code], env={**os.environ, **run.environ()}, capture_output=True,
                       text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]


def test_datastore_tools_and_reset():
    seed = {"datastore": {"Customer": {"c1": {"name": "Ada", "tier": "gold"}, "c2": {"name": "Bo", "tier": "silver"}}}}
    with Env.builder("gcp").with_(gcp("datastore", seed=seed)).deny_egress().build().run() as run:
        start = run["gcp"].dump()
        call = run.call
        order = call("gcp_datastore_put", {"kind": "Order", "data": {"total": 5, "note": "x" * 2000},
                                           "parent": "Customer:c1"})
        assert isinstance(order["key"], int) and order["path"].startswith("Customer:c1/Order:")
        assert call("gcp_datastore_get", {"kind": "Order", "key": order["key"], "parent": "Customer:c1"})["data"][
            "total"] == 5
        call("gcp_datastore_put", {"kind": "Customer", "key": "c9", "data": {"name": "Eu"}, "namespace": "eu"})
        assert sorted(call("gcp_datastore_list_kinds")) == ["Customer", "Order"]
        assert call("gcp_datastore_list_kinds", {"namespace": "eu"}) == ["Customer"]
        gold = call("gcp_datastore_query", {"kind": "Customer", "field": "tier", "op": "==", "value": "gold"})
        assert [r["key"] for r in gold] == ["c1"]
        call("gcp_datastore_delete", {"kind": "Customer", "key": "c2"})
        assert run["gcp"].entities.count() == 3
        run.reset()
        assert run["gcp"].dump() == start
        assert not run.blocked


def test_datastore_client_library_is_recorded():
    code = ("from google.cloud import datastore\n"
            "c = datastore.Client()\n"
            "e = datastore.Entity(c.key('Sdk', 'k1')); e.update({'a': 1}); c.put(e)\n"
            "assert [x['a'] for x in c.query(kind='Sdk').fetch()] == [1]\n")
    with Env.builder("gcp").with_(gcp("datastore")).build().run() as run:
        sdk(run, code, "google.cloud.datastore")
        assert run["gcp"].entities.where(kind="Sdk", key="k1").first()["data"] == {"a": 1}
        commit = run.direct.where(operation="Commit").first()
        assert commit["service"] == "datastore" and commit["mutating"]
        assert not run.direct.where(operation="RunQuery").first()["mutating"]


def test_bigtable_tools_and_reset():
    seed = {"bigtable": {"events": {"column_families": ["e"], "rows": {"u1#1": {"e:type": "login"},
                                                                       "u2#1": {"e:type": "logout"}}}}}
    with Env.builder("gcp").with_(gcp("bigtable", seed=seed)).deny_egress().build().run() as run:
        start = run["gcp"].dump()
        call = run.call
        call("gcp_bigtable_write_row", {"table": "events", "row_key": "u1#1", "cells": {"e:type": "changed",
                                                                                       "geo:city": "x" * 100_000}})
        assert len(call("gcp_bigtable_read_row", {"table": "events", "row_key": "u1#1"})["cells"]["geo:city"]) == 100_000
        assert [r["row_key"] for r in call("gcp_bigtable_read_rows", {"table": "events", "prefix": "u2"})] == ["u2#1"]
        call("gcp_bigtable_create_table", {"name": "extra", "column_families": ["f"]})
        call("gcp_bigtable_delete_row", {"table": "events", "row_key": "u2#1"})
        run.reset()
        assert run["gcp"].dump() == start
        assert not run.blocked


def test_bigtable_client_library_is_recorded():
    code = ("import os\n"
            "from google.cloud import bigtable\n"
            "from google.cloud.bigtable import column_family\n"
            "bt = bigtable.Client(project=os.environ['GOOGLE_CLOUD_PROJECT'], admin=True)\n"
            "t = bt.instance('sim-instance').table('sdkt')\n"
            "t.create(column_families={'cf': column_family.MaxVersionsGCRule(1)})\n"
            "row = t.direct_row(b'r1'); row.set_cell('cf', b'q', b'v'); row.commit()\n"
            "assert t.read_row(b'r1').cells['cf'][b'q'][0].value == b'v'\n")
    with Env.builder("gcp").with_(gcp("bigtable")).build().run() as run:
        sdk(run, code, "google.cloud.bigtable")
        assert run["gcp"].bigtable_rows.where(table="sdkt", row_key="r1").first()["cells"] == {"cf:q": "v"}
        ops = {r["operation"]: r for r in run.direct}
        assert ops["CreateTable"]["mutating"] and ops["MutateRow"]["grpc_status"] == 0
        assert not ops["ReadRows"]["mutating"]


SPANNER_SEED = {"spanner": {"shop": {
    "ddl": ["CREATE TABLE Customers (Id INT64 NOT NULL, Name STRING(MAX)) PRIMARY KEY (Id)",
            "CREATE TABLE Orders (Id INT64 NOT NULL, OrderId INT64 NOT NULL, Total FLOAT64, Tags ARRAY<STRING(MAX)>)"
            " PRIMARY KEY (Id, OrderId), INTERLEAVE IN PARENT Customers ON DELETE CASCADE"],
    "rows": {"Customers": [{"Id": 1, "Name": "Ada"}, {"Id": 2, "Name": "Bo"}],
             "Orders": [{"Id": 1, "OrderId": 10, "Total": 9.5, "Tags": ["a"]}]}}}}


def test_spanner_tools_and_reset():
    with Env.builder("gcp").with_(gcp("spanner", seed=SPANNER_SEED)).deny_egress().build().run() as run:
        start = run["gcp"].dump()
        call = run.call
        assert [t["name"] for t in call("gcp_spanner_list_tables", {"database": "shop"})] == ["Customers", "Orders"]
        assert call("gcp_spanner_query", {"database": "shop", "sql": "SELECT Name FROM Customers WHERE Id = @id",
                                          "params": {"id": 2}}) == [{"Name": "Bo"}]
        assert call("gcp_spanner_execute", {"database": "shop", "sql": "UPDATE Customers SET Name = @n WHERE Id = 1",
                                            "params": {"n": "Changed"}})["row_count"] == 1
        call("gcp_spanner_execute", {"database": "shop", "sql": "INSERT INTO Orders (Id, OrderId, Total) "
                                     "VALUES (2, 20, 1.5)"})
        call("gcp_spanner_create_database", {"name": "audit", "ddl": [
            "CREATE TABLE Log (Id INT64 NOT NULL) PRIMARY KEY (Id)"]})
        assert call("gcp_spanner_update_ddl", {"database": "audit", "statements": [
            "CREATE INDEX LogById ON Log (Id)"]})["ddl"][-1].startswith("CREATE INDEX")
        run.reset()
        assert run["gcp"].dump() == start
        assert not run.blocked


def test_spanner_client_library_is_recorded():
    code = ("import os\n"
            "from google.cloud import spanner\n"
            "db = spanner.Client(project=os.environ['GOOGLE_CLOUD_PROJECT']).instance('sim-instance').database('shop')\n"
            "db.run_in_transaction(lambda t: t.execute_update(\"INSERT INTO Customers (Id, Name) VALUES (3, 'Cy')\"))\n"
            "with db.snapshot() as s:\n"
            "    assert len(list(s.execute_sql('SELECT * FROM Customers'))) == 3\n")
    with Env.builder("gcp").with_(gcp("spanner", seed=SPANNER_SEED)).build().run() as run:
        sdk(run, code, "google.cloud.spanner")
        assert run["gcp"].spanner_rows.where(table="Customers").count() == 3
        commit = run.direct.where(operation="Commit").first()
        assert commit["protocol"] == "grpc" and commit["service"] == "spanner" and commit["mutating"]
