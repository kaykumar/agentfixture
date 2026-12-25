"""The shared integration layer: run.tools(<framework>), AgentTool and args_model (no framework needed)."""

import asyncio
import threading
from typing import Any, Literal, Optional, get_args

import pytest
from pydantic import BaseModel

from agentfixture import Env
from agentfixture import integrations as ig
from agentfixture.components import Payments
from agentfixture.integrations import AgentTool, agent_tools, args_model, available, tools_for

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("x").with_(Payments(charges=CHARGES)).build()


def fake_adapter(run, *, include_world_tools=True, **options):
    return {"tools": [t.name for t in agent_tools(run, include_world_tools=include_world_tools)], **options}


def test_registry_dispatch_and_errors(monkeypatch):
    monkeypatch.setitem(ig.FRAMEWORKS, "fake-fw", f"{__name__}:fake_adapter")
    assert "fake-fw" in available() and available()[:3] == ["anthropic", "openai", "raw"]
    with env().run() as run:
        out = run.tools("Fake_FW", include_world_tools=False, extra=1)  # names are normalised
        assert out["extra"] == 1 and "payments_get_charge" in out["tools"] and "world_wait" not in out["tools"]
        assert tools_for(run, "fake fw", include_world_tools=False)["tools"] == out["tools"]
        with pytest.raises(ValueError, match="Unknown format 'nope'"):
            run.tools("nope")
    monkeypatch.setitem(ig.FRAMEWORKS, "missing", "agentfixture_no_such_module:tools")
    with env().run() as run, pytest.raises(ImportError, match=r"run.tools\('missing'\) needs that framework"):
        run.tools("missing")
    monkeypatch.setitem(ig.FRAMEWORKS, "rel", "._common:agent_tools")  # relative to the integrations package
    with env().run() as run:
        assert all(isinstance(t, AgentTool) for t in run.tools("rel"))


def test_entry_point_frameworks(monkeypatch):
    class EP:
        name, value = "From_Plugin", f"{__name__}:fake_adapter"

    monkeypatch.setattr(ig, "entry_points", lambda group: [EP()] if group == "agentfixture.integrations" else [])
    assert "from-plugin" in available()
    with env().run() as run:
        assert "payments_get_charge" in run.tools("from-plugin")["tools"]


def test_agent_tool_calls_the_live_run():
    with env().run() as run:
        tools = {t.name: t for t in agent_tools(run)}
        get = tools["payments_get_charge"]
        assert get.description and get.input_schema["required"] == ["charge_id"] and "run" not in repr(get)
        assert '"amount": "900.00"' in get(charge_id="ch_1")
        res = get.invoke({"charge_id": "nope"})
        assert res.is_error and "charge_not_found" in res.content  # errors come back as text, never raised
        refund = tools["payments_create_refund"]
        assert '"status"' in refund(charge_id="ch_1", amount=5, reason=None)  # optional None is dropped
        assert asyncio.run(get.acall(charge_id="ch_1")).startswith("{")
        assert asyncio.run(get.ainvoke({"charge_id": "ch_1"})).is_error is False
        assert [a.op for a in run.log if a.actor == "agent"] == ["get_charge", "get_charge", "create_refund",
                                                                  "get_charge", "get_charge"]
        assert issubclass(get.model(), BaseModel)


def test_agent_tools_starts_the_run_and_is_thread_safe():
    run = env().run()
    tools = {t.name: t for t in agent_tools(run, include_world_tools=False)}  # starts the run
    assert run._started and "world_wait" not in tools
    errors = []

    def worker():
        try:
            for _ in range(20):
                tools["payments_get_charge"](charge_id="ch_1")
        except Exception as e:  # pragma: no cover - only on failure
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and len([a for a in run.log if a.op == "get_charge"]) == 80
    run.stop()


def test_args_model_types():
    schema = {
        "type": "object", "description": "Args.",
        "properties": {
            "s": {"type": "string", "description": "a string"},
            "i": {"type": "integer"}, "n": {"type": "number", "default": 1.5}, "b": {"type": "boolean"},
            "e": {"type": "string", "enum": ["a", "b"]},
            "arr": {"type": "array", "items": {"type": "integer"}},
            "obj": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
            "free": {"type": "object"},
            "nullable": {"type": ["string", "null"]},
            "multi": {"type": ["string", "integer"]},
            "any_of": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "one_of": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
            "json": {"type": "string"}, "model_id": {"type": "string"}, "with-dash": {"type": "string"},
            "weird": {"type": "mystery"}, "bad": "not a dict",
        },
        "required": ["s", "json"],
    }
    M = args_model("payments_get-thing", schema)
    assert M.__name__ == "PaymentsGetThing" and M.__doc__ == "Args."
    f = M.model_fields
    assert f["s"].annotation is str and f["s"].is_required() and f["s"].description == "a string"
    assert f["n"].default == 1.5 and f["i"].annotation == Optional[int]
    assert get_args(get_args(f["e"].annotation)[0]) == ("a", "b")
    assert get_args(f["arr"].annotation)[0] == list[int]
    assert issubclass(get_args(f["obj"].annotation)[0], BaseModel)
    assert get_args(f["free"].annotation)[0] == dict[str, Any]
    assert f["nullable"].annotation == Optional[Optional[str]] or f["nullable"].annotation == Optional[str]
    assert get_args(f["multi"].annotation)[0] is Any
    assert f["any_of"].annotation == Optional[int]
    assert get_args(f["one_of"].annotation)[0] is Any
    assert get_args(f["weird"].annotation)[0] is Any and get_args(f["bad"].annotation)[0] is Any
    m = M(s="x", json="j", model_id="m", **{"with-dash": "d"})
    assert m.model_dump(by_alias=True, exclude_none=True) == {"s": "x", "n": 1.5, "json": "j", "model_id": "m",
                                                              "with-dash": "d"}
    assert args_model("", {}).__name__ == "Args" and args_model("t", None).model_fields == {}
    assert Literal  # imported for readers


def test_tool_formats_still_validate():
    with env().run() as run:
        with pytest.raises(ValueError, match="Available: anthropic, openai, raw"):
            run.tools(format="nope")
