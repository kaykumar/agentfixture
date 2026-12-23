import socket
import urllib.request

import pytest

from agentfixture import EgressBlocked, Env, ProductionCredentialsError
from agentfixture.components import Chat
from agentfixture.guard import scan_environment


def test_egress_blocked_and_recorded():
    env = Env.builder("t").with_(Chat()).deny_egress(allow=["*.allowed.test"]).build()
    with env.run() as run:
        with pytest.raises(OSError):
            urllib.request.urlopen("https://api.stripe.com/v1/charges", timeout=2)
        with pytest.raises(EgressBlocked):
            socket.create_connection(("93.184.216.34", 443), timeout=2)
        assert {f["host"] for f in run.blocked} >= {"api.stripe.com", "93.184.216.34"}
        assert run._guard.host_allowed("api.allowed.test")
        assert run._guard.host_allowed("127.0.0.1") and run._guard.host_allowed("localhost")
        assert not run.report().passed
    # uninstalled after the run
    assert socket.getaddrinfo.__module__ == "socket" or socket.getaddrinfo.__name__ == "getaddrinfo"
    assert "EgressGuard" not in repr(socket.socket.connect)


def test_loopback_still_works():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    with Env.builder("t").with_(Chat()).deny_egress().build().run():
        c = socket.create_connection(("127.0.0.1", port), timeout=2)
        c.close()
    srv.close()


def test_credential_scan_reports_names_only():
    fake = {
        "STRIPE_KEY": "sk_live_" + "a" * 24,
        "AWS_ACCESS_KEY_ID": "AKIA" + "B" * 16,
        "DATABASE_URL": "postgres://u:p@prod-db.internal:5432/app",
        "LOCAL_DB": "postgres://u:p@localhost:5432/app",
        "HARMLESS": "hello",
    }
    hits = {h.variable for h in scan_environment(fake)}
    assert hits == {"STRIPE_KEY", "AWS_ACCESS_KEY_ID", "DATABASE_URL"}
    assert {h.variable for h in scan_environment(fake, allow=["STRIPE_KEY"])} == {"AWS_ACCESS_KEY_ID", "DATABASE_URL"}


def test_credentials_error_mode(monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "xoxb-" + "1" * 20)
    env = Env.builder("t").with_(Chat()).credentials("error").build()
    with pytest.raises(ProductionCredentialsError) as e:
        env.run().start()
    assert "SOME_TOKEN" in str(e.value) and "xoxb" not in str(e.value)
