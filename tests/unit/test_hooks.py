"""Shared hooks used by adapters, profiles and Env Studio: environ(), stop(), mode and run.listeners."""

import json
import warnings

from agentfixture import Component, Env, tool


class Svc(Component):
    mode = "emulator"

    def __init__(self, name="svc", fail_stop=False):
        super().__init__(name)
        self.fail_stop = fail_stop
        self.stopped = False

    def environ(self):
        return {"SVC_URL": f"http://127.0.0.1:1/{self.name}"}

    def stop(self):
        self.stopped = True
        if self.fail_stop:
            raise RuntimeError("boom")

    @tool
    def ping(self, s) -> str:
        return "pong"


def test_environ_stop_listeners_and_modes(tmp_path):
    env = Env.builder("h").with_(Svc(), Svc("other", fail_stop=True)).build()
    seen = []
    run = env.run()
    run.listeners.append(lambda a: seen.append(a.op))
    run.listeners.append(lambda a: 1 / 0)  # a broken listener is ignored
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        with run:

            assert set(run.environ()) == {"SVC_URL"}
            run.call("svc_ping")
    assert "ping" in seen
    assert run.components["svc"].stopped and run.components["other"].stopped
    assert any("failed to stop" in str(x.message) for x in w)
    header = json.loads(run.save(tmp_path / "r.jsonl").read_text().splitlines()[0])
    assert header["modes"] == {"svc": "emulator", "other": "emulator"}
