"""The Backlot adapter, against the virtual Backlot in test_adapters_containers_fakes.py and, when this
machine has it (on PATH, or AGENTFIXTURE_TEST_BACKLOT=/path/to/backlot), the real ``backlot`` CLI."""

import json
import os
import shutil
import urllib.request
import warnings

import pytest
from test_adapters_containers_fakes import BUNDLED, fake_cmd, make_docker

from agentfixture import Env
from agentfixture.adapters import Backlot, ServiceError
from agentfixture.adapters import backlot as backlot_module
from agentfixture.sdk import ToolError
from agentfixture.testkit import conformance

REAL = os.environ.get("AGENTFIXTURE_TEST_BACKLOT") or shutil.which("backlot")
BACKENDS = [pytest.param(fake_cmd("backlot"), id="virtual-backlot")]
if REAL:
    BACKENDS.append(pytest.param([REAL], id="real-backlot"))

CORPUS = [
    {"source_type": "slack", "channel": "incidents", "author_email": "ava@acme.test", "created": "2026-02-10T18:00:00Z",
     "content": "Anyone seeing 502s from the gateway?"},
    {"source_type": "slack", "channel": "incidents", "author_email": "bob@acme.test", "created": "2026-02-10T18:01:00Z",
     "content": "Looking now."},
]


@pytest.fixture(params=BACKENDS)
def binary(request):
    return request.param


def post(service, path, run, **kw):
    return run.call("backlot_call_api", {"service": service, "path": path, "method": "POST", **kw})


def slack_channel(run, name):
    """The id a channel is served under (Backlot derives ids; the virtual one uses names)."""
    res = post("slack", "conversations.list", run, form={})
    if res["status"] == 200 and res["body"].get("ok"):
        return next(c["id"] for c in res["body"]["channels"] if c["name"] == name)
    return name


def test_conformance(binary):
    assert conformance(Backlot(CORPUS, binary=binary)).ok


def test_reads_writes_and_the_action_log(binary):
    with Env.builder("t").with_(Backlot(CORPUS, binary=binary)).deny_egress().build().run() as run:
        users = run.call("backlot_list_users")
        assert {u["email"] for u in users} >= {"ava@acme.test", "bob@acme.test"} and "token" not in users[0]
        channel = slack_channel(run, "incidents")
        hist = post("slack", "conversations.history", run, form={"channel": channel})
        assert hist["status"] == 200 and len(hist["body"]["messages"]) == 2
        res = post("slack", "/chat.postMessage", run, form={"channel": channel, "text": "Rolling back now"},
                   as_user="ava@acme.test")
        assert res["status"] == 200 and res["body"]["ok"] is True
        post("slack", "chat.postMessage", run, body={"channel": channel, "text": "As the admin"})
        written = run.call("backlot_changes")
        assert [m["content"] for m in written["slack_messages"]] == ["Rolling back now", "As the admin"]
        assert len(post("slack", "conversations.history", run, form={"channel": channel})["body"]["messages"]) == 4
        gh = run.call("backlot_call_api", {"service": "github", "path": "user", "as_user": "bob@acme.test"})
        assert gh["status"] != 401  # the user's token was accepted (a corpus without GitHub data answers 404)
        linear = post("linear", "", run, body={"query": "{ viewer { name } }"})  # Linear takes a bare token
        assert linear["status"] == 200 and "viewer" in linear["body"]["data"]
        # a vendor's error comes back as the result, the way the vendor shaped it
        assert run.call("backlot_call_api", {"service": "notion", "path": "nowhere"})["status"] in (400, 404)
        for args, code in [({"service": "fax", "path": "x"}, "unknown_service"),
                           ({"service": "s3", "path": "bucket"}, "unsupported"),
                           ({"service": "slack", "path": "auth.test", "as_user": "nobody@acme.test"}, "unknown_user")]:
            with pytest.raises(ToolError, match=code):
                run.call("backlot_call_api", args)
        calls = [a for a in run.log if a.op == "call_api" and not a.error]
        assert [a.args["path"] for a in calls if a.mutating] == ["/chat.postMessage", "chat.postMessage"]
        assert run.components["backlot"].describe()[0].startswith("slack_messages: 2 written")
        assert not run.blocked


def test_snapshot_restore_replays_tool_writes_and_warns_about_others(binary):
    with Env.builder("t").with_(Backlot(CORPUS, binary=binary)).build().run() as run:
        bl = run.components["backlot"]
        channel = slack_channel(run, "incidents")
        post("slack", "chat.postMessage", run, form={"channel": channel, "text": "first"})
        snap = bl.snapshot()
        post("slack", "chat.postMessage", run, form={"channel": channel, "text": "second"})
        bl.restore(snap)
        assert [m["content"] for m in bl.overlay()["slack_messages"]] == ["first"]
        # agent code writing straight to the Slack base URL, outside the tools
        env = run.environ()
        req = urllib.request.Request(env["BACKLOT_SLACK_URL"] + "chat.postMessage", method="POST",
                                     data=json.dumps({"channel": channel, "text": "direct"}).encode(),
                                     headers={"Authorization": f"Bearer {env['BACKLOT_TOKEN']}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            assert json.load(r)["ok"] is True
        snap2 = bl.snapshot()
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            bl.restore(snap2)
        assert any("can't be replayed" in str(x.message) for x in w)
        run.reset()
        assert bl.overlay() == {} and bl.describe() == ["(no writes)"]


def test_environ_and_mcp_command(binary):
    with Env.builder("t").with_(Backlot(CORPUS, binary=binary)).build().run() as run:
        env = run.environ()
        base = env["BACKLOT_URL"]
        assert env["BACKLOT_TOKEN"] == "ae_fake_backlot_admin"
        assert env["BACKLOT_SLACK_URL"] == base + "/slack/api/" and env["BACKLOT_GMAIL_URL"] == base
        assert env["BACKLOT_GITHUB_URL"] == base + "/github" and env["BACKLOT_S3_URL"] == base + "/s3"
        with urllib.request.urlopen(base + "/health") as r:
            assert r.status == 200
        cmd = run.components["backlot"].mcp_command(user="ava@acme.test", sources=["slack"])
        assert cmd[len(binary):] == ["mcp", "--url", base, "--source", "slack", "--user", "ava@acme.test"]
    bl = run.components["backlot"]
    assert bl.environ() == {} and bl.dump() == {"overlay": {}} and bl.describe() == ["(no writes)"]
    with pytest.raises(RuntimeError, match="isn't running"):
        _ = bl.base_url


def test_corpus_is_imported_once_per_process(tmp_path, monkeypatch):
    log = tmp_path / "imports.log"
    monkeypatch.setenv("FAKE_BACKLOT_LOG", str(log))
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text("".join(json.dumps(r) + "\n" for r in CORPUS))
    for c in [Backlot(str(corpus), binary=fake_cmd("backlot")), Backlot(corpus, binary=fake_cmd("backlot")),
              Backlot(binary=fake_cmd("backlot"))]:
        for _ in range(2):
            with Env.builder("t").with_(c).build().run() as run:
                assert run.call("backlot_list_users")
    assert log.read_text().count("import") == 2  # one for the file, one for the bundled corpus


def test_import_and_start_failures(tmp_path, monkeypatch):
    bad = Backlot([{"channel": "x"}], binary=fake_cmd("backlot"))
    with pytest.raises(ServiceError, match="no source_type"):
        Env.builder("t").with_(bad).build().run().start()
    with pytest.raises(ServiceError, match="Couldn't run 'backlot import'"):
        Env.builder("t").with_(Backlot(binary=str(tmp_path / "missing"))).build().run().start()
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ServiceError, match="pip install backlot"):
        Env.builder("t").with_(Backlot()).build().run().start()


def test_broken_meta_endpoints(monkeypatch):
    monkeypatch.setenv("FAKE_BACKLOT_BROKEN", "1")
    run = Env.builder("t").with_(Backlot(CORPUS, binary=fake_cmd("backlot"))).build().run()
    with pytest.raises(ServiceError, match="overlay answered 500"):
        run.start()  # the run's first snapshot reads the overlay
    bl = run.components["backlot"]
    assert bl.dump() == {}  # it stopped without a final state
    monkeypatch.delenv("FAKE_BACKLOT_BROKEN")
    with Env.builder("t").with_(Backlot(CORPUS, binary=fake_cmd("backlot"), admin_token="wrong")).build().run() as run:
        bl = run.components["backlot"]
        bl.admin_token = "not-the-servers"
        with pytest.raises(ServiceError, match="reset answered 403"):
            bl.reset()
        bl._users = None
        monkeypatch.setattr(bl, "http", lambda *a, **k: (500, "down"))
        with pytest.raises(ServiceError, match="users answered 500"):
            bl.users()
        monkeypatch.undo()


def test_unreachable_server_is_a_service_error():
    with Env.builder("t").with_(Backlot(CORPUS, binary=fake_cmd("backlot"))).build().run() as run:
        bl = run.components["backlot"]
        bl._service.stop()
        with pytest.raises(ServiceError, match="didn't answer"):
            bl.overlay()


def test_container_mode_through_a_stand_in_docker(tmp_path, monkeypatch):
    docker, log = make_docker(tmp_path)
    monkeypatch.setattr(backlot_module.shutil, "which", lambda name: None)  # not installed locally
    bundled = Backlot(image="backlot:test", docker=str(docker))
    with Env.builder("t").with_(bundled).build().run() as run:
        assert {u["email"] for u in run.call("backlot_list_users")} == {r["author_email"] for r in BUNDLED}
    assert conformance(Backlot(CORPUS, image="backlot:test", docker=str(docker))).ok
    corpus = tmp_path / "c.jsonl"
    corpus.write_text(json.dumps(CORPUS[0]) + "\n")
    with Env.builder("t").with_(Backlot(corpus, image="backlot:test", docker=str(docker))).build().run() as run:
        assert [u["email"] for u in run.call("backlot_list_users")] == ["ava@acme.test"]
    text = log.read_text()
    assert '"BACKLOT_TELEMETRY=0"' in text and '"DO_NOT_TRACK=1"' in text and "AF_BACKLOT_CORPUS=" in text
    assert not list(tmp_path.glob("pids-*"))
    for corpus, match in [(str(tmp_path), "must be a list of records"),
                          ([dict(CORPUS[0], content="x" * 200_000)], "too big")]:
        with pytest.raises(ServiceError, match=match):
            Env.builder("t").with_(Backlot(corpus, image="backlot:test", docker=str(docker))).build().run().start()
