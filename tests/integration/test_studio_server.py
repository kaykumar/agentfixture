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


# -- join as a person ---------------------------------------------------------------------------
def team_env():
    from agentfixture.components import Email, Slack
    from agentfixture.humans import Human, Live, Scripted, mentioned, reply

    priya = Human("Priya Shah", role="Support lead",
                  behaviour=Scripted(latency=60).on(mentioned(), reply("On it, {author}.")))
    sam = Human("Sam Lee", role="Ops engineer", behaviour=Live())
    return (Env.builder("team")
            .with_(Slack(["general", "ops"], members={"ops": ["agent", "sam"]}), Email("agent@acme.test"),
                   Payments(charges=[{"id": "ch_1", "customer": "cus_1", "amount": "40.00"}]))
            .with_humans(priya, sam)
            .credentials("off").build())


def compose_of(studio):
    page = get(studio.url)[2]
    blob = page.split('<script id="run-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    return json.loads(blob).get("compose")


def act(studio, body, *, token=None, headers=None, raw=None):
    """POST /api/act; returns (status, JSON body)."""
    h = {"Content-Type": "application/json", "X-Studio-Token": token if token is not None else studio._token}
    h.update(headers or {})
    data = raw if raw is not None else json.dumps(body).encode()
    req = urllib.request.Request(studio.url + "api/act", data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_people_act_from_the_page_and_the_agent_sees_it():
    run = team_env().run(seed=1)
    hooked = []
    with run, Studio.attach(run) as studio:
        studio.on_act.append(lambda a: hooked.append((a.actor, a.op)))
        studio.on_act.append(lambda a: 1 / 0)  # a broken hook doesn't fail the message
        info = compose_of(studio)
        assert info["token"] == studio._token and info["limits"]["text"] > 0
        assert [p["handle"] for p in info["people"]] == ["sam", "priya"]  # Live() people first
        assert info["people"][0]["live"] is True and info["people"][1]["live"] is False
        assert info["components"] == {"slack": {"kind": "chat", "channels": {"general": ["agent", "priya", "sam"],
                                                                              "ops": ["agent", "sam"]}},
                                      "email": {"kind": "email", "address": "agent@acme.test"}}
        assert "token" not in get(studio.url + "api/run")[2]  # only the page carries the token
        sse = SSE(studio.url + "api/events?after=1")

        status, body = act(studio, {"person": "sam", "component": "slack", "to": "agent", "text": "Disk is full on db-2"})
        assert status == 200 and body["ok"] and body["result"]["to"] == "agent" and body["seq"] == run.log[-1].seq
        kind, _, a = sse.next()
        assert kind == "action" and a["actor"] == "human:sam" and a["op"] == "send_dm"
        dms = run.call("slack_read_dms", {"with_person": "sam"})
        assert [m["text"] for m in dms] == ["Disk is full on db-2"]

        # a channel post goes through the same path as ctx.post, so other people's triggers fire on it
        status, _ = act(studio, {"person": "sam", "component": "slack", "channel": "#general",
                                 "text": "@priya can you look? {not a placeholder}"})
        assert status == 200
        waited = run.call("world_wait", {"minutes": 5})
        assert any("On it, sam." in n for n in waited["notifications"])
        assert run.log[-1].actor == "human:priya"

        status, body = act(studio, {"person": "@Priya", "component": "email", "to": "agent@acme.test",
                                    "subject": "Refund policy", "text": "Max $300 without approval."})
        assert status == 200 and body["result"]["from"] == "priya@example.test"
        inbox = run.call("email_list_inbox")
        assert inbox[0]["subject"] == "Refund policy"
        assert hooked == [("human:sam", "send_dm"), ("human:sam", "post_message"), ("human:priya", "send_email")]
        assert run.actions.where(actor="human:sam", op="post_message").first().args["text"].endswith("{not a placeholder}")
        sse.close()


def test_studio_act_from_python():
    from agentfixture.studio import ActError

    run = team_env().run()
    studio = Studio.attach(run)
    try:
        with pytest.raises(ActError) as e:
            studio.act("sam", "too early", to="agent")
        assert e.value.code == "not_started" and e.value.status == 409
        with run:
            assert studio.act("sam", "hello", channel="ops")["channel"] == "ops"  # first chat component by default
            assert studio.act("sam", "hi", subject="Hi", to="agent@acme.test")["to"] == "agent@acme.test"
            from agentfixture import ToolError

            with pytest.raises(ToolError):  # the component refuses; the attempt is in the log like any person's
                studio.act("priya", "let me in", channel="ops")
            assert run.log[-1].error.startswith("not_a_member")
    finally:
        studio.close()
    with pytest.raises(ActError) as e:
        studio.act("sam", "after close", to="agent")
    assert e.value.code == "not_live" and not studio.composable


def test_studio_act_needs_the_right_kind_of_component():
    from agentfixture.studio import ActError

    run = tiny_env().run()
    with run, Studio.attach(run) as studio:
        assert compose_of(studio) == {"token": studio._token, "people": [], "components": {},
                                      "limits": {"text": 10_000, "subject": 300}}
        with pytest.raises(ActError, match="unknown_person"):
            studio.act("agent", "hi", to="x")
    env = (Env.builder("pay").with_(Payments()).with_humans(__import__("agentfixture").Human("Ann Bo"))
           .credentials("off").build())
    with env.run() as run, Studio.attach(run) as studio:
        for kw in ({}, {"subject": "s", "to": "a@b.test"}):
            with pytest.raises(ActError) as e:
                studio.act("ann", "hi", **kw)
            assert e.value.code == "unknown_component" and "no " in e.value.message


@pytest.mark.parametrize("body, status, code", [
    ({"person": "nobody", "component": "slack", "to": "agent", "text": "x"}, 400, "unknown_person"),
    ({"person": "agent", "component": "slack", "to": "sam", "text": "x"}, 400, "unknown_person"),
    ({"person": "sam", "component": "nope", "to": "agent", "text": "x"}, 400, "unknown_component"),
    ({"person": "sam", "component": "payments", "to": "agent", "text": "x"}, 400, "unknown_component"),
    ({"person": "sam", "component": "slack", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "slack", "to": "agent", "channel": "ops", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "slack", "to": "agent", "subject": "s", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "email", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "email", "to": "a@b.test", "channel": "ops", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "slack", "to": "agent", "text": "   "}, 400, "empty_message"),
    ({"person": "sam", "component": "slack", "to": "agent", "text": 5}, 400, "invalid_arguments"),
    ({"person": ["sam"], "component": "slack", "to": "agent", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "slack", "to": "agent", "text": "x" * 10_001}, 413, "too_large"),
    ({"person": "sam", "component": "email", "to": "a@b.test", "subject": "s" * 301, "text": "x"}, 413, "too_large"),
    ({"person": "sam", "component": "slack", "to": "agent", "text": "x", "as_agent": True}, 400, "invalid_arguments"),
    ({"component": "slack", "to": "agent", "text": "x"}, 400, "invalid_arguments"),
    ({"person": "sam", "component": "slack", "to": "agent"}, 400, "invalid_arguments"),
    ([1, 2], 400, "bad_json"),
    ({"person": "sam", "component": "slack", "to": "nobody", "text": "x"}, 422, "unknown_person"),  # tool error
])
def test_act_rejects_bad_input(body, status, code):
    run = team_env().run()
    with run, Studio.attach(run) as studio:
        before = len(run.log)
        got = act(studio, body)
        assert got[0] == status and got[1]["error"] == code, got
        assert len(run.log) == before + (1 if status == 422 else 0)  # only the component's refusal is logged


def test_act_request_checks():
    import http.client

    run = team_env().run()
    ok = {"person": "sam", "component": "slack", "to": "agent", "text": "hi"}
    with run, Studio.attach(run) as studio:
        port = int(studio.url.rsplit(":", 1)[1].strip("/"))
        assert act(studio, ok, token="wrong")[0:2] == (403, {"error": "bad_token", "message": act(
            studio, ok, token="")[1]["message"]})
        assert act(studio, ok, headers={"Content-Type": "text/plain"})[1]["error"] == "bad_content_type"
        assert act(studio, ok, headers={"Content-Type": "application/x-www-form-urlencoded"})[0] == 415
        assert act(studio, ok, headers={"Origin": "http://attacker.example"})[0:2] == (403, {
            "error": "bad_origin", "message": "Requests must come from the Studio page itself."})
        assert act(studio, ok, headers={"Origin": "null"})[0] == 403
        assert act(studio, ok, headers={"Host": "attacker.example"})[1]["error"] == "bad_host"
        assert act(studio, ok, raw=b"{nope")[1]["error"] == "bad_json"
        assert act(studio, ok, raw=b"\xff\xfe")[1]["error"] == "bad_json"
        assert act(studio, ok, raw=b"[" * 60_000)[1]["error"] == "bad_json"  # too deeply nested
        assert act(studio, ok, raw=b"x" * (64 * 1024 + 1))[0] == 413
        assert len(run.log) == 1  # nothing above reached the run
        assert act(studio, ok, headers={"Origin": f"http://127.0.0.1:{port}",
                                        "Content-Type": "application/json; charset=utf-8"})[0] == 200
        # no Content-Length, and a path that isn't /api/act
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/api/act")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("X-Studio-Token", studio._token)
        conn.endheaders()
        r = conn.getresponse()
        assert r.status == 411 and json.loads(r.read())["error"] == "length_required"
        conn.close()
        assert act(studio, ok, headers={"Content-Length": "\u00b2"})[0] in (400, 411)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/run", body=b"{}", headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 404
        conn.close()
        with pytest.raises(urllib.error.HTTPError) as e:
            get(studio.url + "api/act")
        assert e.value.code == 404


def test_replays_and_html_files_cannot_act(saved, tmp_path):
    from agentfixture.studio import write_html

    with Studio.replay(saved) as studio:
        assert compose_of(studio) is None and not studio.composable
        body = {"person": "dana", "component": "teams", "to": "agent", "text": "hi"}
        assert act(studio, body) == (403, {"error": "not_live",
                                           "message": "Studio can only post into a live run, not a saved one."})
    html = write_html(saved, tmp_path / "r.html").read_text()
    assert '"compose":' not in html and '"token":' not in html


def test_acts_are_serialized_with_the_agents_tool_calls():
    from agentfixture.integrations import agent_tools

    run = team_env().run()
    with run, Studio.attach(run) as studio:
        post = next(t for t in agent_tools(run) if t.name == "slack_post_message")
        errors = []

        def person(i):
            for j in range(10):
                got = act(studio, {"person": "sam", "component": "slack", "channel": "ops", "text": f"sam {i}.{j}"})
                if got[0] != 200:
                    errors.append(got)

        threads = [threading.Thread(target=person, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for k in range(60):  # the agent keeps working from this thread meanwhile, through an adapter's tool
            post(channel="ops", text=f"agent {k}")
        for t in threads:
            t.join(30)
        assert not errors
        msgs = run.call("slack_read_channel", {"channel": "ops", "limit": 200})
        assert len(msgs) == 120 and len({m["id"] for m in msgs}) == 120
        assert [a.seq for a in run.log] == list(range(1, len(run.log) + 1))
        assert sum(1 for a in run.log if a.actor == "human:sam") == 60


def test_a_component_bug_gets_an_answer(monkeypatch):
    run = team_env().run()
    with run, Studio.attach(run) as studio:
        monkeypatch.setattr(run.components["slack"], "call", lambda *a, **k: 1 / 0)
        got = act(studio, {"person": "sam", "component": "slack", "to": "agent", "text": "hi"})
        assert got[0] == 500 and got[1]["error"] == "internal_error" and "ZeroDivisionError" in got[1]["message"]


def test_demo_agent_answers_people_after_the_run(monkeypatch):
    from agentfixture.studio.demo import _Locked, run_demo_live

    run, studio = run_demo_live(open_browser=False, say=None, log=lambda m: None)
    try:
        assert _Locked(run).log is run.log  # the scripted agent's view of the run is the run
        n = len(run.log)
        studio.act("alex", "quick question", to="agent")
        studio.act("dana", "Any update?", to="support@acme.test", subject="Order 1042")
        studio.act("dana", "Re: thanks", to="support@acme.test", subject="Re: Order 1042")
        studio.act("dana", "@priya @agent hello", channel="Support/general")
        studio.act("marco", "nobody asked me", channel="Finance/general")  # not for the agent: no answer
        new = [(a.actor, a.op) for a in run.log[n:]]
        assert new.count(("agent", "send_dm")) == 1 and new.count(("agent", "send_email")) == 2
        assert new.count(("agent", "post_message")) == 1 and ("human:priya", "post_message") in new
        assert [a.args["subject"] for a in run.log[n:] if a.actor == "agent" and a.op == "send_email"] == [
            "Re: Order 1042", "Re: Order 1042"]
    finally:
        studio.close()
