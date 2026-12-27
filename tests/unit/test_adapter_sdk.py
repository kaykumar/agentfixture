"""The adapter SDK (agentfixture.adapters.sdk): the Adapter base class, run in container mode through the stand-in
docker CLI (agentfixture.testkit.fake_docker) and in local-process mode, against tests/adapter_standin.py."""

import copy
import json
import sys
import time
import urllib.request
import warnings
from pathlib import Path
from typing import Any

import pytest

from agentfixture import Env
from agentfixture.adapters import runtime
from agentfixture.adapters import sdk as adapter_sdk
from agentfixture.adapters.sdk import Adapter, EmulatorState, ServiceError, tool_error
from agentfixture.recorder import HTTPProxy
from agentfixture.sdk import State, ToolError, tool
from agentfixture.testkit import conformance
from agentfixture.testkit.fake_docker import fake_docker

STANDIN = [sys.executable, str(Path(__file__).resolve().parents[1] / "adapter_standin.py")]
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def eventually(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


class Items(Adapter):
    """A list of items, served by the stand-in emulator."""

    name = "items"
    image = "example/items:1.0"
    container_ports = {"port": 9000}
    container_env = {"ITEMS_MODE": "container"}
    container_command = ("--verbose",)
    binary_args = ("--port", "{port}")
    binary_env = {"ITEMS_MODE": "local"}
    ready_path = "/health"
    examples = [("add_item", {"name": "first"}), ("list_items", {})]

    def read_state(self) -> dict[str, Any]:
        return {"items": self.request("GET", "/items").json(), "label": "items"}

    @tool
    def list_items(self, s: State) -> list[dict[str, Any]]:
        """List every item in the emulator."""
        return self.request("GET", "/items").json()

    @tool(mutating=True)
    def add_item(self, s: State, name: str) -> dict[str, Any]:
        """Add an item to the emulator."""
        resp = self.request("POST", "/items", json={"name": name}, headers={"X-Test": "1"})
        if not resp.ok:
            raise tool_error(resp, "add_item")
        return resp.json()


class ResettableItems(Items):
    def reset_emulator(self) -> None:
        self.request("POST", "/reset")
        self.prepare()


@pytest.fixture
def docker(tmp_path):
    fake = fake_docker(tmp_path, servers={"example/items": [*STANDIN, "{port}"]}, fail=["missing/"])
    yield fake
    fake.stop_all()


def build(component):
    return Env.builder("t").with_(component).build()


def test_public_names():
    assert set(adapter_sdk.__all__) <= set(dir(adapter_sdk))
    assert adapter_sdk.Container is runtime.Container and adapter_sdk.wait_http is runtime.wait_http
    from agentfixture.adapters import _cloud

    assert _cloud.http is runtime.http and _cloud.Response is runtime.Response  # moved, still importable


def test_container_mode_end_to_end(docker):
    items = Items(docker=str(docker.path))
    assert items.mode == "emulator" and items.view().options == {"mode": "emulator"}
    with build(items).run() as run:
        comp = run.components["items"]
        assert comp.running and comp.service is not None and comp.recorder is not None
        assert run.call("items_add_item", {"name": "a"}) == {"name": "a"}
        with pytest.raises(ToolError, match="conflict: boom is taken") as err:
            run.call("items_add_item", {"name": "boom"})
        assert err.value.code == "already_exists" and err.value.details == {"status": 409}
        assert run["items"].items.where(name="a").count() == 1 and run["items"].label == "items"
        assert comp.describe() == ["items: 1", "label: items"]
        env = run.environ()
        assert set(env) == {"ITEMS_URL"} and env["ITEMS_URL"] == comp.agent_url() != comp.url()
        assert comp.agent_port() != comp.port()
        with _OPENER.open(env["ITEMS_URL"] + "/env", timeout=10) as r:
            started = json.loads(r.read())
        assert started["env"]["ITEMS_MODE"] == "container"
        assert started["env"]["FAKE_DOCKER_IMAGE"] == "example/items:1.0"
        assert json.loads(started["env"]["FAKE_DOCKER_COMMAND"]) == ["--verbose"]
        assert eventually(lambda: run.direct.where(operation="GET /env").count() == 1)
        assert run.direct.first()["service"] == "items"
        assert comp.request("GET", "/text").text == "plain text"
    assert run["items"].items.count() == 1  # the final state, kept when the run stopped
    assert run.components["items"].describe() == ["items: 1", "label: items"]
    assert not run.components["items"].running and run.components["items"].environ() == {}
    [started_run] = docker.runs()
    assert started_run["image"] == "example/items:1.0" and 9000 in started_run["ports"]
    assert started_run["env"] == {"ITEMS_MODE": "container"} and "agentfixture=1" in started_run["labels"]
    assert docker.running() == []


def test_conformance_in_both_modes(docker):
    assert conformance(Items(docker=str(docker.path))).ok
    assert conformance(Items(binary=STANDIN)).ok
    assert conformance(ResettableItems(docker=str(docker.path))).ok


def test_local_process_mode():
    with build(Items(binary=STANDIN, record=False)).run() as run:
        comp = run.components["items"]
        assert run.environ()["ITEMS_URL"] == comp.url()  # no proxy with record off
        started = comp.request("GET", "/env").json()
        assert started["env"]["ITEMS_MODE"] == "local" and started["argv"] == ["--port", str(comp.port())]


def test_default_restore_restarts_and_replays(docker):
    with build(Items(docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        run.call("items_add_item", {"name": "a"})
        url = run.environ()["ITEMS_URL"]
        port = comp.port()
        snap = comp.snapshot()
        run.call("items_add_item", {"name": "b"})
        comp.restore(snap)
        assert [i["name"] for i in run["items"].items] == ["a"]
        assert comp.port() != port and run.environ()["ITEMS_URL"] == url  # new container, same proxy
        with _OPENER.open(url + "/items", timeout=10) as r:
            assert json.loads(r.read()) == [{"name": "a"}]
        run.reset()
        assert run["items"].items.count() == 0
    assert len(docker.runs()) == 3 and docker.running() == []


def test_restore_warns_about_changes_it_cannot_replay(docker):
    with build(Items(docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        comp.request("POST", "/items", json={"name": "direct"})  # not through a tool: can't be replayed
        snap = comp.snapshot()
        with pytest.warns(UserWarning, match="couldn't bring back the exact state"):
            comp.restore(snap)
        assert run["items"].items.count() == 0


@pytest.mark.filterwarnings("ignore:.*couldn't bring back the exact state")
def test_a_replay_that_fails_warns(docker):
    with build(Items(docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        run.call("items_add_item", {"name": "a"})
        snap = comp.snapshot()
        comp._writes[0] = ("add_item", {"name": "boom"}, "agent")
        with pytest.warns(UserWarning, match=r"replaying add_item\(\{'name': 'boom'\}\) failed"):
            comp.restore(snap)


def test_a_reset_endpoint_avoids_the_restart(docker):
    with build(ResettableItems(docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        snap = comp.snapshot()
        run.call("items_add_item", {"name": "a"})
        comp.restore(snap)
        assert run["items"].items.count() == 0
    assert len(docker.runs()) == 1


class OwnSnapshots(Items):
    def capture(self) -> Any:
        return self.read_state()["items"]


class OwnSnapshotsAndRestore(OwnSnapshots):
    def restore_state(self, snap: Any) -> None:
        self.request("POST", "/reset")
        for item in snap:
            self.request("POST", "/items", json=item)


def test_capture_and_restore_state_go_together(docker):
    with build(OwnSnapshots(docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        with pytest.raises(NotImplementedError, match="must override restore_state"):
            comp.restore(comp.snapshot())
    assert conformance(OwnSnapshotsAndRestore(docker=str(docker.path))).ok


def test_mistakes_and_failures(docker, tmp_path):
    comp = Items(docker=str(docker.path))
    assert comp.environ() == {} and comp.dump() == {} and comp.describe() == ["(empty)"]
    with pytest.raises(RuntimeError, match="isn't running; use it inside env.run"):
        comp.url()
    with pytest.raises(RuntimeError, match="isn't running"):
        comp.snapshot()
    with pytest.raises(RuntimeError, match="isn't running"):
        comp.restore("x")

    class NoImage(Items):
        image = None

    with pytest.raises(ServiceError, match="has no image to run"):
        build(NoImage(docker=str(docker.path))).run().start()
    with pytest.raises(ServiceError, match="pull access denied"):
        build(Items(image="missing/items:1", docker=str(docker.path))).run().start()

    class NeverReady(Items):
        def is_ready(self) -> bool:
            return False

    with pytest.raises(ServiceError, match="didn't become ready within"):
        build(NeverReady(docker=str(docker.path), timeout=0.5)).run().start()
    assert docker.running() == []  # a failed start removes its container


def test_state_reads_and_stopping_a_dead_emulator(docker):
    view = EmulatorState("items", {"items": [{"name": "a"}], "count": 1})
    assert view.items.count() == 1 and view.count == 1 and dir(view) == ["count", "items"]
    assert view.dump() == {"items": [{"name": "a"}], "count": 1} and "items" in repr(view)
    with pytest.raises(AttributeError, match="has no 'nope' in its state"):
        view.nope  # noqa: B018
    with pytest.raises(AttributeError):
        view._private  # noqa: B018

    run = build(Items(docker=str(docker.path))).run().start()
    comp = run.components["items"]
    docker.stop_all()  # the emulator dies under the adapter
    run.stop()
    assert comp.dump() == {} and not comp.running


class Mixed(Items):
    """Items plus an SMTP port and a Postgres port, to check the other recording proxies."""

    container_ports = {"port": 9000, "smtp": 1025, "pg": 5432}
    http_ports = ("port",)
    ready_path = None

    def start_recording(self, recorder) -> None:
        super().start_recording(recorder)
        self.record_smtp()
        self.record_postgres()


def test_other_proxies_follow_a_restart(docker):
    with build(Mixed(image="other/image:1", docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        smtp, pg, web = comp._proxies["smtp"], comp._proxies["pg"], comp._proxies["port"]
        assert isinstance(web, HTTPProxy) and comp.agent_port("smtp") == smtp.port != comp.port("smtp")
        assert smtp.target == ("127.0.0.1", comp.port("smtp")) and pg.target == ("127.0.0.1", comp.port("pg"))
        comp.reset_emulator()
        assert smtp.target == ("127.0.0.1", comp.port("smtp")) and web.target == comp.url()
        with _OPENER.open(comp.agent_url("port", "/anything"), timeout=10) as r:  # the default stand-in server
            assert r.status == 200 and json.loads(r.read()) == {}
    comp = Items(record=False, docker=str(docker.path))
    with build(comp).run() as run:
        with pytest.raises(RuntimeError, match="only with record on"):
            run.components["items"].record_http()


def test_copies_share_no_configuration_or_handles(docker):
    original = Items(docker=str(docker.path), examples=[("list_items", {})])
    original.container_env = {"ITEMS_MODE": "a"}
    clone = copy.deepcopy(original)
    clone.container_env["ITEMS_MODE"] = "b"
    clone.examples.append(("add_item", {"name": "x"}))
    assert original.container_env == {"ITEMS_MODE": "a"} and original.examples == [("list_items", {})]
    with build(original).run() as run:
        running = run.components["items"]
        again = copy.deepcopy(running)
        assert again.service is None and again.recorder is None and again._store is None and again._writes == []


def test_make_service_without_named_ports(docker):
    class Bare(Items):
        container_ports = {}
        http_ports = ()

        def read_state(self) -> dict[str, Any]:
            return {}

    svc = Bare(binary="emulator").make_service()
    assert svc.port_names == ["port"] and svc.wait is None
    with build(Bare(docker=str(docker.path))).run() as run:
        assert run.environ() == {}
        with pytest.raises(KeyError, match="no port 'port'"):
            run.components["items"].url()


def test_no_warnings_on_a_clean_restore(docker):
    with build(Items(docker=str(docker.path))).run() as run:
        comp = run.components["items"]
        run.call("items_add_item", {"name": "a"})
        snap = comp.snapshot()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            comp.restore(snap)


def test_an_emulator_that_dies_before_it_is_ready():
    # listens (so the port opens), never answers HTTP, and exits after a second
    code = ("import socket, sys, time\n"
            "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[-1]))); s.listen(); time.sleep(1)\n")

    class Dies(Items):
        binary_args = ("{port}",)

    with pytest.raises(ServiceError, match="exited before it became ready"):
        build(Dies(binary=[sys.executable, "-c", code], timeout=20)).run().start()
