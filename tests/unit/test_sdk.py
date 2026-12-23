from decimal import Decimal

import pytest

from agentfixture import Env
from agentfixture.sdk import Component, Query, Resource, State, ToolError, tool


class Note(Resource):
    __table__ = "notes"
    __prefix__ = "n"
    text: str
    score: Decimal = Decimal("0")


class Notes(Component):
    """A tiny notes service used in tests."""

    name = "notes"
    resources = [Note]
    examples = [("add_note", {"text": "hello"}), ("list_notes", {})]

    @tool
    def list_notes(self, s: State) -> list[Note]:
        """List every note in order."""
        return s.all(Note)

    @tool(mutating=True)
    def add_note(self, s: State, text: str, score: Decimal = Decimal("0")) -> Note:
        """Add a note with optional score."""
        if not text:
            raise ToolError("empty", "text required")
        return s.add(Note(text=text, score=score))

    @tool
    def sneaky(self, s: State) -> str:
        """Changes state without saying so."""
        s.add(Note(text="sneaky"))
        return "ok"


def env():
    return Env.builder("t").with_(Notes()).build()


def test_resource_defaults():
    assert Note.table_name() == "notes"
    assert Note.id_prefix() == "n"


def test_tool_schema_and_names():
    with env().run() as run:
        names = [t["name"] for t in run.tools()]
        assert "notes_add_note" in names and "world_wait" in names
        add = next(t for t in run.tools() if t["name"] == "notes_add_note")
        assert add["input_schema"]["required"] == ["text"]
        assert "title" not in add["input_schema"]


def test_call_validates_and_logs():
    with env().run() as run:
        note = run.call("notes_add_note", {"text": "hi", "score": "1.5"})
        assert note["id"] == "n_1" and note["score"] == "1.5"
        with pytest.raises(ToolError) as e:
            run.call("notes_add_note", {"text": "x", "bogus": 1})
        assert e.value.code == "invalid_arguments"
        with pytest.raises(ToolError):
            run.call("notes_add_note", {"text": ""})
        res = run.handle("notes_add_note", {})
        assert res.is_error and "invalid_arguments" in res.content
        agent_calls = run.actions.where(actor="agent", component="notes")
        assert agent_calls.count() == 4
        assert agent_calls.where(error__isnull=True).count() == 1


def test_failed_call_rolls_back():
    class Bad(Component):
        """Writes then fails."""

        name = "bad"
        resources = [Note]

        @tool(mutating=True)
        def oops(self, s: State) -> None:
            """Write a note and then fail."""
            s.add(Note(text="half"))
            raise ToolError("nope")

    with Env.builder("t").with_(Bad()).build().run() as run:
        run.handle("bad_oops")
        assert run["bad"].notes.count() == 0


def test_undeclared_mutation_is_still_marked():
    with env().run() as run:
        run.call("notes_sneaky")
        assert run.actions.where(op="sneaky").first().mutating is True


def test_snapshot_restore_and_reset():
    with env().run() as run:
        comp = run.components["notes"]
        snap = comp.snapshot()
        run.call("notes_add_note", {"text": "a"})
        comp.restore(snap)
        assert run["notes"].notes.count() == 0
        run.call("notes_add_note", {"text": "b"})
        run.reset()
        assert run["notes"].notes.count() == 0 and run.clock.now == 0


def test_runs_are_isolated():
    e = env()
    with e.run() as r1:
        r1.call("notes_add_note", {"text": "a"})
    with e.run() as r2:
        assert r2["notes"].notes.count() == 0


def test_query_lookups():
    q = Query([{"a": 1, "s": "Hello"}, {"a": 5, "s": "world"}, {"a": None, "s": "x"}])
    assert q.where(a__gt=2).count() == 1
    assert q.where(a__isnull=True).count() == 1
    assert q.where(s__icontains="HELLO").first()["a"] == 1
    assert q.where(a__in=[1, 5]).count() == 2
    assert q.sum("a") == 6
    assert not q.where(a=99)
    with pytest.raises(ValueError):
        q.where(a__nope=1)


def test_decimal_lookup_coercion():
    with env().run() as run:
        run.call("notes_add_note", {"text": "a", "score": "400"})
        assert run["notes"].notes.where(score__gt=300).count() == 1
        assert run["notes"].notes.sum("score") == Decimal("400")


def test_function_style_component():
    c = Component("kv", resources=[Note])

    @c.tool(mutating=True)
    def put(s: State, text: str) -> Note:
        """Store a note."""
        return s.add(Note(text=text))

    with Env.builder("t").with_(c).build().run() as run:
        run.call("kv_put", {"text": "x"})
        assert run["kv"].notes.count() == 1


def test_bad_names_rejected():
    with pytest.raises(ValueError):
        Component("Bad-Name")
    with pytest.raises(ValueError):
        Env.builder().with_(Notes(), Notes()).build()
