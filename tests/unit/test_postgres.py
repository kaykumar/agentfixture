"""The Postgres adapter, against a real PostgreSQL server started from this machine's binaries.

Container mode runs through a stand-in ``docker`` that starts the same real server, so no Docker is
needed. Tests that need a server skip when PostgreSQL or psycopg isn't installed.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest
from test_adapters_containers_fakes import make_docker, pg_bin_dir

from agentfixture import Env
from agentfixture.adapters import Postgres, Process, ServiceError
from agentfixture.adapters.postgres import dsn_hosts, is_local_dsn, is_mutating_tag, jsonable
from agentfixture.sdk import ToolError
from agentfixture.testkit import conformance

PG_BIN = pg_bin_dir()
try:
    import psycopg
except ImportError:  # pragma: no cover - psycopg is in the dev extra
    psycopg = None

needs_server = pytest.mark.skipif(PG_BIN is None or psycopg is None,
                                  reason="needs PostgreSQL binaries (initdb, postgres) and psycopg")

SCHEMA = """
CREATE TABLE customers (id serial PRIMARY KEY, name text NOT NULL, balance numeric(10, 2), joined date);
CREATE SCHEMA billing;
CREATE TABLE billing.invoices (id int PRIMARY KEY, customer int, paid boolean);
"""
SEED = """
INSERT INTO customers (name, balance, joined) VALUES ('Ada', 10.50, '2026-01-02'), ('Bob', 3, NULL);
INSERT INTO billing.invoices VALUES (1, 1, true);
"""


@pytest.fixture(scope="module")
def pg_server():
    if PG_BIN is None or psycopg is None:
        pytest.skip("needs PostgreSQL binaries and psycopg")
    root = tempfile.mkdtemp(prefix="afpg", dir="/tmp" if os.path.isdir("/tmp") else None)  # short: socket paths
    subprocess.run([f"{PG_BIN}/initdb", "-D", f"{root}/data", "-U", "postgres", "--auth=trust", "-E", "UTF8"],
                   check=True, capture_output=True)
    server = Process([f"{PG_BIN}/postgres", "-D", f"{root}/data", "-p", "{port}", "-k", root,
                      "-c", "listen_addresses=127.0.0.1", "-c", "fsync=off"], timeout=30).start()
    port = server.ports["port"]
    dsn = f"host=127.0.0.1 port={port} user=postgres dbname=postgres"
    deadline = time.monotonic() + 30
    while True:
        try:
            psycopg.connect(dsn).close()
            break
        except psycopg.OperationalError:
            if time.monotonic() > deadline:  # pragma: no cover
                raise
            time.sleep(0.1)
    yield {"dsn": dsn, "port": port, "socket": root}
    server.stop()
    shutil.rmtree(root, ignore_errors=True)


def databases(dsn):
    with psycopg.connect(dsn) as c:
        return {r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'af_%'")}


# --------------------------------------------------------------------------- no server needed

@pytest.mark.parametrize("dsn,hosts,local", [
    ("host=127.0.0.1 port=5432 dbname=x", ["127.0.0.1"], True),
    ("dbname=x", [""], True),
    ("host=/tmp dbname=x", ["/tmp"], True),
    ("host='localhost,::1' dbname=x", ["localhost", "::1"], True),
    ("host=db.internal dbname=x", ["db.internal"], False),
    ("hostaddr=10.0.0.5 dbname=x", ["10.0.0.5"], False),
    ("postgresql://u:p@localhost:5432/x", ["localhost"], True),
    ("postgres://u@[::1]:5432/x", ["[::1]"], True),
    ("postgresql://u@/x?host=/var/run/postgresql", ["", "/var/run/postgresql"], True),
    ("postgresql://u:p@prod.example.com/x", ["prod.example.com"], False),
    ("postgresql://u@localhost,prod.example.com/x", ["localhost", "prod.example.com"], False),
])
def test_dsn_hosts_and_local_check(dsn, hosts, local):
    assert dsn_hosts(dsn) == hosts
    assert is_local_dsn(dsn) is local


def test_a_remote_dsn_is_refused_before_anything_starts():
    with pytest.raises(ValueError, match="Only a server on this machine"):
        Postgres(dsn="postgresql://admin:secret@prod-db.example.com:5432/app")


def test_value_helpers(tmp_path):
    import datetime as dt
    import decimal
    import uuid

    assert jsonable(decimal.Decimal("2.50")) == 2.5 and jsonable(decimal.Decimal("3")) == 3
    assert jsonable(dt.date(2026, 1, 2)) == "2026-01-02" and jsonable(memoryview(b"\x01\xff")) == "01ff"
    assert jsonable({"a": [decimal.Decimal("1.5"), None]}) == {"a": [1.5, None]}
    assert jsonable(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert [is_mutating_tag(t) for t in ["SELECT 3", "UPDATE 0", "UPDATE 2", "INSERT 0 1", "CREATE TABLE", "", "SHOW"]] \
        == [False, False, True, True, True, False, False]
    f = tmp_path / "schema.sql"
    f.write_text("CREATE TABLE t (x int);")
    assert Postgres(schema=str(f)).schema == Postgres(schema=f).schema == "CREATE TABLE t (x int);"
    assert Postgres(seed_sql="INSERT 1").seed_sql == "INSERT 1"


def test_missing_driver_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    env = Env.builder("t").with_(Postgres(dsn="host=127.0.0.1")).build()
    with pytest.raises(ImportError, match=r"agentfixture\[postgres\]"):
        env.run().start()


def test_not_running_yet():
    pg = Postgres()
    assert pg.environ() == {} and pg.dump() == {} and pg.describe() == []
    with pytest.raises(RuntimeError, match="isn't running"):
        pg.sql("SELECT 1")


# --------------------------------------------------------------------------- a real local server

@needs_server
def test_conformance_reads_and_writes(pg_server):
    pg = Postgres(SCHEMA, SEED, dsn=pg_server["dsn"], allow_writes=True, examples=[
        ("list_tables", {}),
        ("describe_table", {"table": "customers"}),
        ("query", {"sql": "SELECT name FROM customers ORDER BY id"}),
        ("execute", {"sql": "UPDATE customers SET balance = 0 WHERE name = 'Ada'"}),
        ("execute", {"sql": "INSERT INTO billing.invoices VALUES (2, 2, false)"}),
    ])
    assert conformance(pg).ok
    assert databases(pg_server["dsn"]) == set()  # every run dropped its databases


@needs_server
def test_tools_match_the_sqlite_database(pg_server):
    env = Env.builder("t").with_(Postgres(SCHEMA, SEED, dsn=pg_server["dsn"], allow_writes=True)).build()
    with env.run() as run:
        assert run.call("sql_list_tables") == ["billing.invoices", "customers"]
        cols = run.call("sql_describe_table", {"table": "customers"})
        assert cols[0] == {"column": "id", "type": "integer", "not_null": True, "primary_key": True}
        assert run.call("sql_describe_table", {"table": "billing.invoices"})[2]["type"] == "boolean"
        with pytest.raises(ToolError, match="table_not_found"):
            run.call("sql_describe_table", {"table": "nope"})
        res = run.call("sql_query", {"sql": "SELECT name, balance, joined FROM customers ORDER BY id"})
        assert res == {"columns": ["name", "balance", "joined"], "rows": [["Ada", 10.5, "2026-01-02"], ["Bob", 3, None]],
                       "row_count": 2, "truncated": False}
        assert run.call("sql_query", {"sql": "SELECT * FROM generate_series(1, 5)", "limit": 2})["truncated"] is True
        assert run.call("sql_query", {"sql": "SELECT '100%' AS pct"})["rows"] == [["100%"]]
        assert run.call("sql_query", {"sql": "SHOW server_version"})["columns"] == ["server_version"]
        # read-only means read-only, however the SQL is phrased
        for sql, code in [("DELETE FROM customers", "sql_error"), ("SELECT 1; DELETE FROM customers", "sql_error"),
                          ("WITH d AS (DELETE FROM customers RETURNING *) SELECT * FROM d", "sql_error"),
                          ("COMMIT", "not_a_query"), ("SET search_path = billing", "not_a_query"),
                          ("SELECT * FROM missing", "sql_error")]:
            with pytest.raises(ToolError, match=code):
                run.call("sql_query", {"sql": sql})
        assert run.call("sql_query", {"sql": "SELECT count(*) FROM customers"})["rows"] == [[2]]
        assert run.call("sql_execute", {"sql": "UPDATE customers SET name = 'x' WHERE id = 99"}) == \
            {"rows_affected": 0, "status": "UPDATE 0"}
        assert run.call("sql_execute", {"sql": "INSERT INTO customers (name) VALUES ('Cy')"})["rows_affected"] == 1
        with pytest.raises(ToolError, match="sql_error"):
            run.call("sql_execute", {"sql": "INSERT INTO customers (id, name) VALUES (1, 'dup')"})
        assert run.components["sql"].sql("SELECT name FROM customers WHERE id = %s", (3,)) == [("Cy",)]
        assert run.components["sql"].sql("CREATE INDEX ON customers (name)") == []
        logged = [(a.op, a.mutating) for a in run.log if a.component == "sql" and not a.error]
        assert ("execute", False) in logged and ("execute", True) in logged  # UPDATE 0 changed nothing
        assert all(not m for op, m in logged if op != "execute")
        assert run.components["sql"].describe() == ["table billing.invoices: 1 rows", "table customers: 3 rows"]
    # the state stays readable after the run stops
    assert run.components["sql"].dump()["sql"]["customers"][2] == [3, "Cy", None, None]
    assert run.components["sql"].describe()[1] == "table customers: 3 rows"


@needs_server
def test_writes_can_be_turned_off(pg_server):
    with Env.builder("t").with_(Postgres(SCHEMA, dsn=pg_server["dsn"])).build().run() as run:
        res = run.handle("sql_execute", {"sql": "DELETE FROM customers"})
        assert res.is_error and "writes_disabled" in res.content


@needs_server
def test_agent_code_uses_database_url_and_restore_rolls_it_back(pg_server):
    with Env.builder("t").with_(Postgres(SCHEMA, SEED, dsn=pg_server["dsn"])).build().run() as run:
        env = run.environ()
        assert env["DATABASE_URL"].startswith("postgresql://postgres@127.0.0.1:")
        assert env["PGDATABASE"] in env["DATABASE_URL"] and env["PGHOST"] == "127.0.0.1" and "PGPASSWORD" not in env
        agent = psycopg.connect(env["DATABASE_URL"], autocommit=True)  # what agent code would do
        agent.execute("DELETE FROM customers")
        assert run.call("sql_query", {"sql": "SELECT count(*) FROM customers"})["rows"] == [[0]]
        run.reset()  # back to the snapshot taken when the run started
        with pytest.raises(psycopg.OperationalError):
            agent.execute("SELECT 1")  # the restore disconnected it
        agent.close()
        with psycopg.connect(env["DATABASE_URL"]) as again:
            assert again.execute("SELECT count(*) FROM customers").fetchone() == (2,)
        pg = run.components["sql"]
        snap = pg.snapshot()
        pg.sql("DELETE FROM billing.invoices")
        pg.restore(snap)
        assert pg.sql("SELECT count(*) FROM billing.invoices") == [(1,)]
        names = databases(pg_server["dsn"])
        assert {env["PGDATABASE"], f"{env['PGDATABASE']}_s1", f"{env['PGDATABASE']}_s2"} <= names
    assert databases(pg_server["dsn"]) == set()


@needs_server
def test_snapshot_retries_while_a_session_lingers(pg_server, monkeypatch):
    with Env.builder("t").with_(Postgres(SCHEMA, dsn=pg_server["dsn"])).build().run() as run:
        pg = run.components["sql"]
        agent = psycopg.connect(run.environ()["DATABASE_URL"])
        real = pg._disconnect_everyone
        calls = []

        def first_one_misses_the_agent():
            calls.append(1)
            if len(calls) == 1:
                pg._conn.close()
                pg._conn = None
                return
            real()

        monkeypatch.setattr(pg, "_disconnect_everyone", first_one_misses_the_agent)
        pg.snapshot()
        assert len(calls) >= 2
        agent.close()


@needs_server
def test_socket_and_url_dsns(pg_server):
    sock = f"host={pg_server['socket']} port={pg_server['port']} user=postgres dbname=postgres"
    with Env.builder("t").with_(Postgres(SCHEMA, dsn=sock, record=False)).build().run() as run:
        url = run.environ()["DATABASE_URL"]
        assert url.startswith("postgresql://postgres@/af_sql_") and "?host=%2F" in url
        assert run.call("sql_list_tables") == ["billing.invoices", "customers"]
    with Env.builder("t").with_(Postgres(SCHEMA, dsn=sock)).build().run() as run:
        url = run.environ()["DATABASE_URL"]  # the recording proxy listens on TCP and forwards to the socket
        assert url.startswith("postgresql://postgres@127.0.0.1:") and "/af_sql_" in url
        with psycopg.connect(url, autocommit=True) as agent:
            assert agent.execute("SELECT count(*) FROM customers").fetchone() == (0,)
        assert run.direct.where(operation="SELECT", sql__icontains="from customers").exists()
    url_dsn = f"postgresql://postgres:pw@localhost:{pg_server['port']}/postgres"
    with Env.builder("t").with_(Postgres(dsn=url_dsn, record=False)).build().run() as run:
        env = run.environ()
        assert env["PGHOST"] == "localhost" and env["PGPASSWORD"] == "pw"
        assert env["DATABASE_URL"].startswith(f"postgresql://postgres:pw@localhost:{pg_server['port']}/af_sql_")
    with Env.builder("t").with_(Postgres(dsn=url_dsn)).build().run() as run:
        env = run.environ()
        assert env["PGHOST"] == "127.0.0.1" and env["PGPASSWORD"] == "pw" and env["PGPORT"] != str(pg_server["port"])


@needs_server
def test_bad_schema_fails_the_run_and_cleans_up(pg_server):
    env = Env.builder("t").with_(Postgres("CREATE TABLE broken (", dsn=pg_server["dsn"])).build()
    with pytest.raises(ValueError, match="schema or seed failed"):
        env.run().start()
    assert databases(pg_server["dsn"]) == set()


@needs_server
def test_container_mode_through_a_stand_in_docker(tmp_path):
    docker, log = make_docker(tmp_path)
    pg = Postgres(SCHEMA, SEED, docker=str(docker), allow_writes=True,
                  examples=[("query", {"sql": "SELECT * FROM customers"}),
                            ("execute", {"sql": "DELETE FROM customers"})])
    assert conformance(pg).ok
    with Env.builder("t").with_(pg).build().run() as run:
        env = run.environ()
        assert env["PGPASSWORD"] == "ae_fake_postgres" and env["PGUSER"] == "postgres"
        assert env["DATABASE_URL"].startswith("postgresql://postgres:ae_fake_postgres@127.0.0.1:")
        with psycopg.connect(env["DATABASE_URL"]) as agent:
            assert agent.execute("SELECT count(*) FROM customers").fetchone() == (2,)
    text = log.read_text()
    assert '"POSTGRES_PASSWORD=ae_fake_postgres"' in text and '"postgres:16-alpine"' in text
    assert '"fsync=off"' in text and text.count('"rm"') == 3  # three runs, three containers removed
    assert not list(tmp_path.glob("pids-*"))


def test_container_that_fails_to_start(tmp_path):
    pytest.importorskip("psycopg")
    docker, _ = make_docker(tmp_path)
    env = Env.builder("t").with_(Postgres(image="fail/postgres", docker=str(docker))).build()
    with pytest.raises(ServiceError, match="pull access denied"):
        env.run().start()
