"""The check expression language: what it accepts, what it rejects, and how it evaluates."""

from decimal import Decimal

import pytest

from agentfixture.scenario.expr import Expr, ExprError, Scope, compile_expr
from agentfixture.sdk.query import Query
from agentfixture.spec import Action


class Rec:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def method(self):  # pragma: no cover - must never be reachable
        raise AssertionError("called")


REFUNDS = Query([Rec(amount=Decimal("45.00"), at=10.0, reason="lamp"),
                 Rec(amount=Decimal("500"), at=20.0, reason="Desk"),
                 Rec(amount=Decimal("900"), at=30.0, reason=None)])
ACTIONS = Query([
    Action(1, 0.0, "email", "send_email", {"to": "dana@example.test"}, None, None, True, "agent"),
    Action(2, 5.0, "db", "query", {"sql": "SELECT 1"}, None, "boom", False, "agent"),
])


class Payments:
    refunds = REFUNDS
    name = "payments"


NAMES = {"payments": Payments(), "actions": ACTIONS, "now": 99.0, "info": {"k": "v", "n": [1, 2, 3]}}


def ev(src, names=NAMES):
    return compile_expr(src, names.keys()).evaluate(names)


# -- evaluation ----------------------------------------------------------------


@pytest.mark.parametrize("src,expected", [
    ("payments.refunds.count()", 3),
    ("payments.refunds.count", 3),  # zero-argument methods work without parentheses too
    ("payments.refunds.where(amount > 300).count() == 2", True),
    ("payments.refunds.where(amount__gt=300).count()", 2),
    ("payments.refunds.where(amount > 50000).count == 0", True),
    ("payments.refunds.where(amount >= 500 and amount < 900).first().at", 20.0),
    ("payments.refunds.exclude(amount > 100).count()", 1),
    ("payments.refunds.where(reason == null).count()", 1),
    ("payments.refunds.where(reason is None).count()", 1),
    ("payments.refunds.where(reason is not None).count()", 2),
    ("payments.refunds.where('desk' in lower(reason)).count()", 1),
    ("payments.refunds.where(at < now).count()", 3),  # outer names are visible inside where()
    ("payments.refunds.sum('amount')", Decimal("1445.00")),
    ("payments.refunds.sum('amount') <= 1445.0", True),
    ("payments.refunds.values('at')", [10.0, 20.0, 30.0]),
    ("max(payments.refunds.values('amount'))", Decimal("900")),
    ("min(1, 2)", 1),
    ("abs(-3)", 3),
    ("len(payments.refunds)", 3),
    ("len(null)", 0),
    ("payments.refunds.exists()", True),
    ("payments.refunds.where(amount > 1000).first()", None),
    ("payments.refunds.where(amount > 1000).first().at", None),
    ("payments.refunds.where(amount > 1000).first().at <= 5", False),  # missing values are never smaller
    ("payments.refunds.last().amount == 900", True),
    ("payments.refunds.all()[0].reason", "lamp"),
    ("payments.refunds[5]", None),
    ("payments.refunds[-1].amount", Decimal("900")),
    ("actions.where(component='email', op='send_email').count()", 1),
    ("actions.where(args['to'] == 'dana@example.test').exists()", True),
    ("actions.where(error__isnull=True).count()", 1),
    ("actions.first().args.to", "dana@example.test"),
    ("actions.first().args['missing']", None),
    ("actions.first().t + 60 * 15 <= 900", True),
    ("info.k", "v"),
    ("info['n'][1]", 2),
    ("info.n.count()", 3),  # plain lists get the same methods
    ("info.nope.count()", None),
    ("now / 3", 33.0),
    ("7 // 2 + 7 % 2 - 1", 3),
    ("-now", -99.0),
    ("+now", 99.0),
    ("not payments.refunds.exists() or true", True),
    ("false and now.count()", False),  # short-circuits, so the bad call never runs
    ("true or now.count()", True),
    ("null or 0", 0),
    ("(money('refund $1,200.50 now') or 0) > 1000", True),
    ("money(null)", None),
    ("upper('a') == 'A' and lower(null) == null and upper(null) is null", True),
    ("2 in [1, 2, 3] and 4 not in [1, 2]", True),
    ("'x' in null", False),
    ("1 < 2 < 3", True),
    ("1 < 3 < 2", False),
    ("payments.refunds.first().amount == '45.00'", True),
    ("payments.refunds.first().amount == 45", True),
    ("payments.refunds.first().amount + 0.5 == 45.5", True),
    ("payments.refunds.first().amount in [45, 46]", True),
    ("payments.refunds.first().amount != 46", True),
    ("payments.name == 'payments'", True),
    ("TRUE and True and not None", True),
])
def test_evaluates(src, expected):
    assert ev(src) == expected


def test_scope_and_helpers():
    e = compile_expr("x + 1")
    assert e.evaluate({"x": 1}) == 2 and e.truthy({"x": 1})
    assert repr(e) == "Expr('x + 1')"
    soft = Scope.from_dict({}, missing_is_null=True)
    assert soft.has("anything") and compile_expr("y").evaluate(soft) is None
    with pytest.raises(ExprError, match="Unknown name 'x'"):
        compile_expr("x").evaluate({})
    assert isinstance(e, Expr)


def test_where_on_dicts_and_actions():
    rows = Query([{"amount": 5, "to": "a"}, {"amount": 50, "to": "b"}])
    assert compile_expr("rows.where(amount > 10 and to == 'b').count()").evaluate({"rows": rows}) == 1
    # a record method name is not a field: falls back to outer names, then null
    assert compile_expr("rows.where(to_dict == null).count()").evaluate({"rows": ACTIONS}) == 2


@pytest.mark.parametrize("src,match", [
    ("payments.refunds.oops", "has no field 'oops'"),
    ("payments.missing", "has no field 'missing'"),
    ("payments.refunds.first().method", "not a field"),
    ("'a' + 'b'", "Arithmetic needs numbers"),
    ("-'a'", "Can't negate"),
    ("1 / 0", "Division by zero"),
    ("'a' < 1", "Can't compare str with int"),
    ("1 in 'abc'", "needs text on the left"),
    ("1 in 5", "Can't look inside"),
    ("now[0]", "Can't index"),
    ("info.n['a']", "whole numbers"),
    ("now.count()", "works on lists of records"),
    ("payments.refunds.where(amount__bogus=1)", "Unknown lookup"),
    ("payments.refunds.values()", "values"),
    ("min()", "min()"),
])
def test_runtime_errors_are_clear(src, match):
    with pytest.raises(ExprError, match=match):
        ev(src)


def test_attribute_errors_from_tables_pass_through():
    class View:
        def __getattr__(self, name):
            raise AttributeError(f"Component 'x' has no table {name!r} (tables: a)")

    with pytest.raises(ExprError, match="has no table 'b'"):
        compile_expr("v.b").evaluate({"v": View()})


def test_error_repr_and_column():
    err = ExprError("bad", 4)
    assert str(err) == "bad (at column 5)" == repr(err)
    assert str(ExprError("plain")) == "plain"


# -- rejection at load time ---------------------------------------------------------


@pytest.mark.parametrize("src,match", [
    ("__import__('os')", "underscore"),
    ("__import__('os').system('ls')", "underscore"),
    ("payments.__class__", "underscore"),
    ("payments.refunds.__class__.__subclasses__()", "underscore"),
    ("payments._c", "underscore"),
    ("_secret", "underscore"),
    ("payments.refunds.where(_x=1)", "underscore"),
    ("(lambda: 1)()", "Lambda functions are not allowed"),
    ("lambda: 1", "Lambda functions are not allowed"),
    ("[x for x in payments.refunds]", "Comprehensions are not allowed"),
    ("{x for x in actions}", "Comprehensions are not allowed"),
    ("{x: 1 for x in actions}", "Comprehensions are not allowed"),
    ("any(x for x in actions)", "Function 'any' is not allowed"),
    ("sum(x for x in actions)", "Function 'sum' is not allowed"),
    ("eval('1')", "Function 'eval' is not allowed"),
    ("open('/etc/passwd')", "Function 'open' is not allowed"),
    ("getattr(payments, 'x')", "Function 'getattr' is not allowed"),
    ("payments.refunds.model_dump()", r"Method \.model_dump\(\) is not allowed"),
    ("'abc'.upper()", r"Method \.upper\(\) is not allowed"),
    ("f'{now}'", "F-strings are not allowed"),
    ("now if true else 1", "'x if y else z' expressions are not allowed"),
    ("(y := 1)", "The := operator is not allowed"),
    ("{'a': 1}", "Dict literals"),
    ("{1, 2}", "Set literals"),
    ("2 ** 1000000", r"The \*\* operator is not allowed"),
    ("1 << 1000", "The << operator is not allowed"),
    ("~1", "The ~ operator is not allowed"),
    ("b'x'", "Literal b'x' is not allowed"),
    ("...", "Literal Ellipsis is not allowed"),
    ("now[1:2]", "Slices"),
    ("len(*actions)", r"\*args"),
    ("payments.refunds.where(**info)", r"\*\*kwargs"),
    ("len(x=1)", "doesn't take keyword arguments"),
    ("payments.refunds.count(x=1)", "doesn't take keyword arguments"),
    ("payments.refunds.where(amount > 1, amount < 5)", "at most one condition"),
    ("len", "len is a function"),
    ("paymnts.refunds", "Unknown name 'paymnts'. Did you mean 'payments'?"),
    ("info()", "Function 'info' is not allowed"),
    ("payments.refunds[0]()", "Only these functions can be called"),
    ("x = 1", "Not a valid expression"),
    ("import os", "Not a valid expression"),
    ("", "empty"),
    ("   ", "empty"),
    ("1 +" * 1000 + "1", "too long"),
    ("+".join(["1"] * 500), "too complex"),
])
def test_rejected_at_load_time(src, match):
    with pytest.raises(ExprError, match=match):
        compile_expr(src, NAMES.keys())


def test_not_text():
    with pytest.raises(ExprError, match="must be text"):
        compile_expr(5)  # type: ignore[arg-type]


def test_multiline_expressions_and_unknown_names_inside_where():
    e = compile_expr("payments.refunds.where(anything_goes > 1)\n  .count() >= 0", ["payments"])
    assert e.evaluate(NAMES) is True
    # without a list of known names (rule conditions), any name is accepted
    assert compile_expr("whatever == 1").evaluate(Scope.from_dict({}, missing_is_null=True)) is False


@pytest.mark.parametrize("src,expected", [
    ("45 == payments.refunds.first().amount", True),  # Decimal on the right
    ("payments.refunds.first().amount == null", False),
    ("payments.refunds.first().amount == 'not a number'", False),
    ("null[0]", None),
    ("null.count()", None),
    ("info.rows.where(items.where(x > 1).exists()).count()", 1),  # where() inside where()
])
def test_edge_cases(src, expected):
    names = {**NAMES, "info": {"rows": [{"items": [{"x": 1}]}, {"items": [{"x": 2}]}]}}
    assert ev(src, names) == expected


def test_errors_inside_where_keep_their_message():
    with pytest.raises(ExprError, match="Can't compare str with Decimal"):
        ev("payments.refunds.where(reason < amount).count()")
