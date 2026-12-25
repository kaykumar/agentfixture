"""Env Studio over HTTP: replay and live servers, Server-Sent Events, and the CLI commands."""

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from agentfixture import Env
from agentfixture.cli import main
from agentfixture.components import Payments
from agentfixture.studio import Studio


@pytest.fixture
def saved(tmp_path):
    from agentfixture.demo import run_demo

    return run_demo(verbose=False).save(tmp_path / "demo.jsonl")


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read().decode()


class SSE:
    """A tiny Server-Sent Events reader for tests."""

    def __init__(self, url, headers=None):
        self.resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5)

    def next(self):
        event = {}
        while True:
            line = self.resp.readline().decode()
            if not line:
                raise EOFError
            line = line.rstrip("\n")
            if not line:
                if "event" in event:
                    return event["event"], int(event["id"]), json.loads(event["data"])
                event = {}
                continue
            if line.startswith(":"):
                continue
            k, _, v = line.partition(": ")
            event[k] = v

    def until(self, kind):
        seen = []
        while True:
            ev = self.next()
            seen.append(ev)
            if ev[0] == kind:
                return seen

    def close(self):
        self.resp.close()


def tiny_env():
    return (Env.builder("tiny")
            .with_(Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "40.00"}]))
            .credentials("off").build())


# -- replay --------------------------------------------------------------------------------
def test_replay_server_serves_page_and_run(saved):
    with Studio.replay(saved) as studio:
        assert studio.url.startswith("http://127.0.0.1:") and "replay" in repr(studio)
        status, ctype, page = get(studio.url)
        assert status == 200 and ctype.startswith("text/html")
        assert "acme-refunds" in page and "api.stripe.com" in page
        _, ctype, body = get(studio.url + "api/run")
        data = json.loads(body)
        assert ctype == "application/json" and data["done"] is True and data["live"] is False
        assert len(data["actions"]) == 22 and data["cursor"] == 22 + 1 + 1 + 1  # actions, finding, checks, done
        assert get(studio.url + "favicon.ico")[0] == 204
        with pytest.raises(urllib.error.HTTPError) as e:
            get(studio.url + "nope")
        assert e.value.code == 404
        studio.finish()  # nothing to do for a saved run
        # a page that connects late still gets everything from its cursor on
        sse = SSE(studio.url + "api/events?after=20")
        events = sse.until("done")
        sse.close()
        assert [k for k, _, _ in events] == ["action", "action", "finding", "checks", "done"]
    studio.close()  # closing twice is fine


def test_server_only_answers_requests_for_localhost(saved):
    with Studio.replay(saved) as studio:
        port = studio.url.rsplit(":", 1)[1].strip("/")
        with pytest.raises(urllib.error.HTTPError) as e:
            get(studio.url, headers={"Host": "attacker.example"})
        assert e.value.code == 403
        assert get(studio.url, headers={"Host": f"localhost:{port}"})[0] == 200


# -- live ------------------------------------------------------------------------------------
def test_live_studio_streams_actions_findings_and_checks():
    env = tiny_env()
    run = env.run()
    studio = Studio.attach(run)
    try:
        assert "live" in repr(studio)
        sse = SSE(studio.url + "api/events?after=0")
        with run:
            assert sse.next()[0:2] == ("action", 0)  # run_started
            assert studio.clients == 1 and studio.wait_for_client(0)
            run.call("payments_get_charge", {"charge_id": "ch_1"})
            kind, _, a = sse.next()
            assert kind == "action" and a["op"] == "get_charge" and a["result"]["amount"] == "40.00"
            run.findings.append({"kind": "egress_blocked", "host": "example.com", "port": 443, "t": 2.0})
            run.call("payments_create_refund", {"charge_id": "ch_1", "amount": "5"})
            kind, _, f = sse.next()
            assert kind == "finding" and f["host"] == "example.com"
            assert sse.next()[2]["op"] == "create_refund"
            # a page loaded now gets the run so far embedded, with a cursor to continue from
            page = get(studio.url)[2]
            assert "get_charge" in page and "create_refund" in page and '"live": true' in page
            snap = json.loads(get(studio.url + "api/run")[2])
            assert snap["done"] is False and len(snap["actions"]) == 3 and snap["cursor"] == 4
            run.check(lambda: True, "always passes")
            studio.finish()
            events = sse.until("done")
            assert events[0][0] == "checks" and events[0][2][0]["name"] == "always passes"
        sse.close()
    finally:
        studio.close()
    assert studio._on_action not in run.listeners


def test_live_studio_resumes_with_last_event_id_and_handles_reset():
    env = tiny_env()
    run = env.run()
    with run, Studio.attach(run) as studio:  # attached after start: the existing log is included
        run.call("payments_list_charges")
        sse = SSE(studio.url + "api/events?after=bad", headers={"Last-Event-ID": "0"})
        assert sse.next()[1] == 1  # resumes after event 0
        run.reset()
        assert [k for k, _, _ in sse.until("action")] == ["reset", "action"]
        snap = json.loads(get(studio.url + "api/run")[2])
        assert [a["op"] for a in snap["actions"]] == ["run_reset"]
        sse.close()


def test_closing_ends_open_streams_and_wait_returns():
    run = tiny_env().run()
    studio = Studio.attach(run)
    sse = SSE(studio.url + "api/events")
    threading.Timer(0.2, studio.close).start()
    t0 = time.monotonic()
    studio.wait()  # returns once closed
    assert time.monotonic() - t0 < 5
    with pytest.raises((EOFError, OSError)):
        while True:
            sse.next()
    sse.close()
    studio.wait(0)


def test_keepalive_comments_while_idle(monkeypatch):
    from agentfixture.studio import server

    monkeypatch.setattr(server, "KEEPALIVE_SECONDS", 0.05)
    run = tiny_env().run()
    with Studio.attach(run) as studio:
        resp = urllib.request.urlopen(studio.url + "api/events", timeout=5)
        lines = [resp.readline() for _ in range(4)]
        resp.close()
    assert b": keep-alive\n" in lines


def test_studio_closes_quietly_when_a_page_disconnects():
    run = tiny_env().run()
    with run, Studio.attach(run) as studio:
        sse = SSE(studio.url + "api/events")
        sse.next()
        sse.close()
        for _ in range(50):  # writes to a closed connection must not break the run
            run.call("payments_list_charges")
        for _ in range(100):
            if studio.clients == 0:
                break
            time.sleep(0.02)
        assert studio.clients == 0


# -- CLI ---------------------------------------------------------------------------------------
def test_cli_studio_out_writes_one_html_file(saved, tmp_path, capsys):
    out = tmp_path / "run.html"
    assert main(["studio", str(saved), "--out", str(out)]) == 0
    html = out.read_text()
    assert "acme-refunds" in html and "Dana got a reply within 15 minutes" in html
    assert "works offline" in capsys.readouterr().out


def test_cli_studio_errors(tmp_path, capsys):
    assert main(["studio", str(tmp_path / "missing.jsonl")]) == 2
    bad = tmp_path / "bad.jsonl"
    bad.write_text("nope\n")
    assert main(["studio", str(bad), "--no-open", "--serve-for", "0"]) == 2
    assert main(["studio", str(bad), "--out", str(tmp_path / "x.html")]) == 2
    err = capsys.readouterr().err
    assert "no such file" in err and "not valid JSON" in err


def test_cli_studio_serves_opens_browser_and_stops(saved, capsys, monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(get(url)[0]) or True)
    assert main(["studio", str(saved), "--serve-for", "0"]) == 0
    assert opened == [200]
    assert "Env Studio is replaying demo.jsonl at http://127.0.0.1:" in capsys.readouterr().out


def test_cli_studio_stops_on_ctrl_c(saved, capsys, monkeypatch):
    def interrupt(self, timeout=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(Studio, "wait", interrupt)
    assert main(["studio", str(saved), "--no-open"]) == 0
    assert "Press Ctrl-C to stop." in capsys.readouterr().out


def test_cli_demo_with_studio_no_browser(capsys):
    assert main(["demo", "--studio", "--no-open", "--serve-for", "0", "--quiet"]) == 0
    out = capsys.readouterr().out
    assert "Env Studio: http://127.0.0.1:" in out and "5/6 passed" in out
    assert "Env Studio is showing the run at" in out


def test_cli_demo_with_studio_streams_to_an_open_page(capsys, monkeypatch):
    got = {}

    def browser(url):
        def watch():
            get(url)
            sse = SSE(url + "api/events")
            got["events"] = sse.until("done")
            sse.close()

        got["thread"] = threading.Thread(target=watch)
        got["thread"].start()
        return True

    monkeypatch.setattr("webbrowser.open", browser)
    assert main(["demo", "--studio", "--pace", "0.001", "--serve-for", "2"]) == 0  # time for a slow client
    got["thread"].join(10)
    kinds = [k for k, _, _ in got["events"]]
    assert kinds.count("action") == 22 and "finding" in kinds and kinds[-2:] == ["checks", "done"]
    assert "agent refunds $500 and emails Dana" in capsys.readouterr().out


def test_demo_live_runs_anyway_when_no_page_connects(monkeypatch):
    from agentfixture.studio.demo import run_demo_live

    logs = []
    monkeypatch.setattr("webbrowser.open", lambda url: False)
    run, studio = run_demo_live(wait_for_page=0.01, say=None, log=logs.append)
    studio.close()
    assert "No browser connected yet" in logs[1] and len(run.log) == 22
