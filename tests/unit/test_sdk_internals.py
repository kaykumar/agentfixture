"""Edge cases of the component SDK: State, StateView, seeding, registration and the store."""

from decimal import Decimal

import pytest

from agentfixture import Env
from agentfixture.sdk import Component, Query, Resource, State, ToolError, tool
from agentfixture.sdk.component import plural, snake
from agentfixture.sdk.store import Store


class Item(Resource):
    name: str
    qty: int = 0


class Box(Resource):
    __table__ = "boxes"
    __prefix__ = "bx"
    label: str


class Shop(Component):
    """A tiny shop used to poke at State."""

    name = "shop"
    resources = [Item, Box]

    @tool(mutating=True)
    def add(self, s: State, name: str, qty: int = 0) -> Item:
        """Add an item to the shop."""
        return s.add(Item(name=name, qty=qty))

    @tool
    def one(self, s: State, name: str) -> Item:
        """Find exactly one item by name."""
        return s.one(Item, name=name)

    @tool(mutating=True)
    def rename(self, s: State, id: str, name: str) -> Item:
        """Rename an item."""
        return s.update(s.require(Item, id), name=name)

    @tool(mutating=True)
    def remove(self, s: State, id: str) -> str:
        """Delete an item."""
        s.delete(s.require(Item, id))
        return "deleted"

    @tool
    def big(self, s: State) -> int:
        """Count items with qty over 5."""
        return s.query(Item).where(qty__gt=5).count()

    @tool
    def context(self, s: State) -> dict:
        """Report what the State knows about the caller and the clock."""
        return {"who": s.who, "now": s.now, "time": s.time.isoformat(), "at": s.time_of(60),
                "people": sorted(s.people), "run": s.run is not None, "roll": s.rng.random() < 1}

    @tool
    def crash(self, s: State) -> None:
        """A bug in the component."""
        raise RuntimeError("boom")


def shop_env(**kw):
    return Env.builder("t").with_(Shop(**kw)).build()


def test_naming_helpers():
    assert snake("RefundRequest") == "refund_request"
    assert plural("policy") == "policies"
    assert plural("day") == "days"
    assert plural("box") == "boxes" and plural("match") == "matches" and plural("dish") == "dishes"
    assert plural("bus") == "buses" and plural("note") == "notes"
    assert Item.table_name() == "items" and Item.id_prefix() == "item"
    assert Box.table_name() == "boxes" and Box.id_prefix() == "bx"


def test_tool_error_to_dict():
    e = ToolError("over_limit", amount=Decimal("5"))
    assert e.message == "over limit"
    assert e.to_dict() == {"error": "over_limit", "message": "over limit", "details": {"amount": "5"}}
    assert ToolError("x", "why").to_dict() == {"error": "x", "message": "why"}


def test_state_records_lifecycle():
    with shop_env().run() as run:
        a = run.call("shop_add", {"name": "apple", "qty": 9})
        run.call("shop_add", {"name": "pear"})
        assert a["id"] == "item_1"
        assert run.call("shop_one", {"name": "pear"})["id"] == "item_2"
        with pytest.raises(ToolError) as e:
            run.call("shop_one", {"name": "kiwi"})
        assert e.value.code == "item_not_found"
        assert run.call("shop_big") == 1
        assert run.call("shop_rename", {"id": "item_1", "name": "green apple"})["name"] == "green apple"
        assert run.call("shop_remove", {"id": "item_2"}) == "deleted"
        with pytest.raises(ToolError) as e:
            run.call("shop_remove", {"id": "item_2"})
        assert e.value.code == "item_not_found"
        assert run["shop"].items.values("name") == ["green apple"]


def test_add_rejects_duplicate_ids():
    def seed(s: State) -> None:
        s.add(Item(id="x", name="first"))
        s.add(Item(id="x", name="second"))

    with pytest.raises(ToolError) as e:
        shop_env(seed=seed).run().start()
    assert e.value.code == "already_exists"


def test_state_context_inside_and_outside_a_run():
    with shop_env().run() as run:
        ctx = run.call("shop_context")
        assert ctx["who"] == "agent" and ctx["run"] and ctx["roll"]
        assert ctx["people"] == ["agent"]
        assert ctx["at"] == "2026-01-05 09:01"
        assert ctx["time"].startswith("2026-01-05T09:00")

    loose = Shop()
    loose._store = Store()  # a component used without a run
    s = State(loose, "human:ann")
    assert s.who == "ann" and s.now == 0.0 and s.people == {} and s.run is None
    assert s.time.year == 2026 and s.time_of(90) == "t+90s"


def test_internal_errors_are_logged_then_raised():
    with shop_env().run() as run:
        with pytest.raises(RuntimeError):
            run.call("shop_crash")
        last = run.log[-1]
        assert last.op == "crash" and last.error.startswith("internal_error")


def test_calling_outside_a_run_or_unknown_tool():
    with pytest.raises(RuntimeError):
        Shop().call("add", {"name": "x"})
    with shop_env().run() as run:
        comp = run.components["shop"]
        with pytest.raises(ToolError) as e:
            comp.call("nope")
        assert e.value.code == "unknown_tool" and run.log[-1].op == "nope"


def test_seed_forms():
    rows = {"items": [{"name": "a"}, Item(name="b")], "Box": [{"label": "L"}]}
    with shop_env(seed=rows).run() as run:
        assert run["shop"].items.values("name") == ["a", "b"]
        assert run["shop"].boxes.first().id == "bx_1"
    with shop_env(seed=[Item(name="c"), Box(label="M")]).run() as run:
        assert run["shop"].items.count() == 1 and run["shop"].boxes.count() == 1
    with pytest.raises(KeyError):
        shop_env(seed={"nope": [{}]}).run().start()


def test_state_view():
    with shop_env(seed=[Item(name="a", qty=3)]).run() as run:
        view = run["shop"]
        assert view.all(Item).count() == 1
        assert sorted(dir(view)) == ["boxes", "items"]
        assert view.dump()["items"][0]["name"] == "a"
        with pytest.raises(AttributeError, match="tables: items, boxes"):
            _ = view.nothing
        with pytest.raises(AttributeError):
            _ = view._private


def test_component_introspection():
    shop = Shop()
    assert "shop" in repr(shop) and "add" in repr(shop)
    assert shop.summary == "A tiny shop used to poke at State."
    assert shop.view().kind == "table" and shop.dump() == {}
    with shop_env(seed=[Item(name="a")]).run() as run:
        assert run.components["shop"].describe() == ["items: 1"]
        assert run.components["shop"].visible_to("agent") == []
        assert run.components["shop"].notify(run.log[-1], "agent") is None
    comp = run.components["shop"]
    comp.teardown()
    assert comp._store is None
    comp.teardown()  # twice is fine


def test_registration_rules():
    c = Component("kv")
    with pytest.raises(ValueError):
        c.tool(lambda s: None, name="Bad Name")

    with pytest.raises(TypeError):
        @c.tool
        def splat(s: State, *args: int) -> None:
            """Takes varargs."""

    @c.tool(description="Explicit description", risk="money")
    def pay(s: State, amount: Decimal) -> str:
        return "ok"

    @c.tool
    def no_doc(s: State) -> str:
        return "ok"

    specs = {t.name: t for t in c.tools()}
    assert specs["pay"].description == "Explicit description" and specs["pay"].risk == "money"
    assert specs["no_doc"].description == "no doc"
    assert c.tool_names() == ["pay", "no_doc"]


def test_query_helpers():
    q = Query([{"n": 1, "s": "abc"}, {"n": 2, "s": None}, {"n": 3, "s": "xyz"}])
    assert q.exclude(n=2).values("n") == [1, 3]
    assert q.exclude(lambda r: r["n"] > 1).count() == 1
    assert q.last()["n"] == 3 and q[1]["n"] == 2 and len(q) == 3
    assert q.all() == list(q) and repr(q) == "Query(3 items)"
    assert q.where(s__startswith="ab").count() == 1
    assert q.where(s__contains="y").count() == 1
    assert q.where(n__gte=2, n__lte=2, n__ne=3).count() == 1
    assert q.where(n__lt=2).count() == 1
    assert Query([]).first() is None and Query([]).last() is None and not Query([]).exists()
    assert Query([]).sum("n") == 0

    class Obj:
        amount = Decimal("10")

    objs = Query([Obj()])
    assert objs.where(amount__gt="9.5").count() == 1
    assert objs.where(amount="not-a-number").count() == 0
    assert objs.where(missing__isnull=True).count() == 1


def test_store_basics():
    st = Store()
    st.put("k", "a", {"v": 1})
    st.put("k", "a", {"v": 2})
    assert st.get("k", "a") == {"v": 2} and st.next_seq("k") == 2
    snap = st.snapshot("s1")
    st.delete("k", "a")
    assert st.get("k", "a") is None and st.dump() == {}
    st.restore(snap)
    assert st.all("k") == [{"v": 2}]
    with pytest.raises(KeyError):
        st.restore("missing")
    st.close()
