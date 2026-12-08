"""How a value is read depends on where it sits in the query.

peewee reads a non-node value in one of three ways, decided by its position:

1. **Structural lists** (``Case`` branches, insert rows, ``ValuesList`` rows,
   ``SQL`` params): iterated, whatever the iterable's type.
2. **Operands** (``in_()``, the right side of a comparison, a function
   argument, a ``CASE`` value): wrapped in ``Value(x)``, which unpacks ``x``
   only when it is one of ``peewee.multi_types`` (list, tuple, set, frozenset,
   range, generator). Anything else (``map``, ``zip``, ``iter()``, a dict, a
   dict view, a string) is a single parameter.
3. **Column values** (``update(col=x)``, insert row values): passed whole to
   the column's ``db_value``, never unpacked, not even a list.

These tests pin down that rufee reads every position exactly as peewee does,
in ``rust`` and in ``shadow`` mode. They compare against peewee's own render of
a fresh, identical query, so the values are built by factories.
"""

import json
import re

import peewee
import pytest
from peewee import Case, Value, fn

import rufee
from rufee import _context

MODES = ["rust", "shadow"]


class JSONTextField(peewee.TextField):
    """A JSON column stored as text: ``db_value`` serialises the whole value."""

    def db_value(self, value):
        if value is None or isinstance(value, peewee.Node):
            return value
        return json.dumps(value)

    def python_value(self, value):
        return value if value is None else json.loads(value)


@pytest.fixture
def Doc(db):
    class Doc(peewee.Model):
        name = peewee.CharField()
        qty = peewee.IntegerField(default=0)
        data = JSONTextField(null=True)
        raw = peewee.Field(null=True)  # no conversion: the parameter is the object itself

        class Meta:
            database = db
            table_name = "doc"

    return Doc


_ADDRESS = re.compile(r" at 0x[0-9a-f]+")


def _normalize(params):
    """Parameters comparable across two fresh queries.

    A single-parameter iterator reaches ``CharField.db_value`` and becomes
    ``'<map object at 0x...>'``; the address differs between two objects.
    """
    out = []
    for p in params:
        if isinstance(p, str):
            p = _ADDRESS.sub(" at 0x", p)
        elif not isinstance(p, (int, float, bytes, type(None))):
            p = type(p).__name__
        out.append(p)
    return out


def _render(db, query):
    sql, params = db.get_sql_context().sql(query).query()
    return sql, _normalize(params)


def _peewee(db, make_query):
    rufee.configure(mode="off")
    try:
        return _render(db, make_query())
    finally:
        rufee.configure(mode="rust")


def _rufee(db, make_query, mode):
    rufee.configure(mode=mode)
    result = _render(db, make_query())
    if mode == "shadow":
        assert rufee.stats.shadow == 1
        assert rufee.stats.mismatch == 0
    else:
        assert rufee.stats.rust == 1
    assert rufee.stats.errors == 0
    return result


# --- 2. operands: only peewee.multi_types are unpacked ----------------------

_d = {"a": 1, "b": 2}

# name -> (factory, unpacked)
OPERANDS = {
    "list": (lambda: ["a", "b"], True),
    "tuple": (lambda: ("a", "b"), True),
    "set": (lambda: {"a", "b"}, True),
    "frozenset": (lambda: frozenset("ab"), True),
    "range": (lambda: range(2), True),
    "generator": (lambda: (k for k in "ab"), True),
    "map": (lambda: map(str, "ab"), False),
    "zip": (lambda: zip("ab"), False),
    "filter": (lambda: filter(None, "ab"), False),
    "iter": (lambda: iter(["a", "b"]), False),
    "dict": (lambda: dict(_d), False),
    "dict.keys()": (lambda: _d.keys(), False),
    "dict.values()": (lambda: _d.values(), False),
    "dict.items()": (lambda: _d.items(), False),
    "str": (lambda: "ab", False),
}


def test_operand_table_matches_peewee_multi_types():
    # The table above is the spec; keep it in sync with peewee itself.
    for name, (make, unpacked) in OPERANDS.items():
        assert isinstance(make(), peewee.multi_types) is unpacked, name


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(OPERANDS))
def test_in_operand(db, Doc, mode, name):
    make, unpacked = OPERANDS[name]
    query = lambda: Doc.select(Doc.id).where(Doc.name.in_(make()))  # noqa: E731
    expected = _peewee(db, query)
    assert ("IN (" in expected[0]) is unpacked
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(OPERANDS))
def test_comparison_operand(db, Doc, mode, name):
    make, unpacked = OPERANDS[name]
    query = lambda: Doc.select(Doc.id).where(Doc.name == make())  # noqa: E731
    expected = _peewee(db, query)
    assert ('"name" = (' in expected[0]) is unpacked
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(OPERANDS))
def test_function_argument(db, Doc, mode, name):
    make, unpacked = OPERANDS[name]
    query = lambda: Doc.select(fn.COALESCE(Doc.name, make()).alias("x"))  # noqa: E731
    expected = _peewee(db, query)
    assert ('"name", (' in expected[0]) is unpacked
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(OPERANDS))
def test_case_then_value(db, Doc, mode, name):
    make, unpacked = OPERANDS[name]
    query = lambda: Doc.select(Case(Doc.name, [("a", make())], 0).alias("x"))  # noqa: E731
    expected = _peewee(db, query)
    assert ("THEN (" in expected[0]) is unpacked
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
def test_unpacked_iterator_reaches_driver_as_caller_object(db, Doc, mode):
    # A non-multi iterator is one parameter. With no converter on the column,
    # the driver must get the caller's object, not a rufee stand-in.
    rufee.configure(mode=mode)
    m = map(str, "ab")
    sql, params = db.get_sql_context().sql(Doc.select(Doc.id).where(Doc.raw == m)).query()
    assert params == [m] and params[0] is m
    assert next(m) == "a"  # never iterated


# --- 1. structural lists: every iterable is iterated ------------------------

BRANCHES = {
    "list": lambda: [("a", 1), ("b", 2)],
    "tuple": lambda: (("a", 1), ("b", 2)),
    "generator": lambda: ((k, v) for k, v in _d.items()),
    "map": lambda: map(tuple, [("a", 1), ("b", 2)]),
    "zip": lambda: zip("ab", (1, 2)),
    "iter": lambda: iter([("a", 1), ("b", 2)]),
    "dict.items()": lambda: _d.items(),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(BRANCHES))
def test_case_branches_accept_any_iterable(db, Doc, mode, name):
    query = lambda: Doc.select(Case(Doc.name, BRANCHES[name](), 0).alias("x"))  # noqa: E731
    expected = _peewee(db, query)
    assert expected[0].count("WHEN") == 2
    assert expected[1] == ["a", 1, "b", 2, 0]
    assert _rufee(db, query, mode) == expected


# --- 3. column values: passed whole to db_value -----------------------------

# name -> (factory, json the column receives, or the exception peewee raises)
COLUMN_VALUES = {
    "list": (lambda: ["a", "b"], '["a", "b"]'),
    "tuple": (lambda: ("a", "b"), '["a", "b"]'),
    "dict": (lambda: {"k": 1}, '{"k": 1}'),
    "set": (lambda: {"a"}, TypeError),
    "generator": (lambda: (k for k in "ab"), TypeError),
    "map": (lambda: map(str, "ab"), TypeError),
}


def _write_queries(Doc, value):
    return {
        "update": lambda: Doc.update(data=value()),
        "insert": lambda: Doc.insert(name="n", data=value()),
        "insert_many": lambda: Doc.insert_many([{"name": "n", "data": value()}]),
    }


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["update", "insert", "insert_many"])
@pytest.mark.parametrize("name", list(COLUMN_VALUES))
def test_json_column_value_is_serialised_whole(db, Doc, mode, kind, name):
    make, expected_json = COLUMN_VALUES[name]
    query = _write_queries(Doc, make)[kind]
    if expected_json is TypeError:
        # json.dumps refuses it, with or without rufee.
        rufee.configure(mode="off")
        with pytest.raises(TypeError):
            _render(db, query())
        rufee.configure(mode=mode)
        with pytest.raises(TypeError):
            _render(db, query())
        assert rufee.stats.rejected == 1
        return
    expected = _peewee(db, query)
    assert expected[1].count(expected_json) == 1  # one parameter, the whole value
    assert expected[0].count("?") == len(expected[1])
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
def test_plain_column_value_list_is_one_parameter(db, Doc, mode):
    query = lambda: Doc.update(name=["a", "b"])  # noqa: E731
    expected = _peewee(db, query)
    assert expected == ('UPDATE "doc" SET "name" = ?', ["['a', 'b']"])
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
def test_json_column_round_trip(db, Doc, mode):
    rufee.configure(mode=mode)
    db.connect()
    db.create_tables([Doc])
    Doc.insert(name="n", data=["a", "b"]).execute()
    Doc.update(data={"k": [1, 2]}).where(Doc.name == "n").execute()
    assert Doc.get(Doc.name == "n").data == {"k": [1, 2]}
    assert rufee.stats.mismatch == 0


# --- 2 meets 3: a JSON column compared against a list -----------------------


@pytest.mark.parametrize("mode", MODES)
def test_json_column_compared_to_list_is_unpacked(db, Doc, mode):
    # The operand is unpacked first, then db_value runs on each element:
    # "data = (?, ?)" with '"a"', '"b"', which matches no stored '["a", "b"]'.
    # rufee must reproduce peewee here, not repair it.
    query = lambda: Doc.select(Doc.id).where(Doc.data == ["a", "b"])  # noqa: E731
    expected = _peewee(db, query)
    assert expected == ('SELECT "t1"."id" FROM "doc" AS "t1" WHERE ("t1"."data" = (?, ?))',
                        ['"a"', '"b"'])
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
def test_json_column_compared_to_wrapped_list(db, Doc, mode):
    # Value(..., unpack=False) keeps the list whole: one serialised parameter.
    query = lambda: Doc.select(Doc.id).where(  # noqa: E731
        Doc.data == Value(["a", "b"], Doc.data.db_value, unpack=False))
    expected = _peewee(db, query)
    assert expected[1] == ['["a", "b"]']
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
def test_json_column_compared_to_dict(db, Doc, mode):
    # A dict is not a multi type, so it stays whole without any wrapping.
    query = lambda: Doc.select(Doc.id).where(Doc.data == {"k": 1})  # noqa: E731
    expected = _peewee(db, query)
    assert expected[1] == ['{"k": 1}']
    assert _rufee(db, query, mode) == expected


@pytest.mark.parametrize("mode", MODES)
def test_json_column_in_list_of_lists(db, Doc, mode):
    query = lambda: Doc.select(Doc.id).where(Doc.data.in_([["a"], ["b"]]))  # noqa: E731
    expected = _peewee(db, query)
    assert "IN ((?), (?))" in expected[0]
    assert expected[1] == ['"a"', '"b"']
    assert _rufee(db, query, mode) == expected


# --- 6. Tuple(...).in_ / not_in: a collection of tuples ---------------------

# Nested multi values render as ((?, ?), (?, ?)). A Tuple left side has no
# converter, so a non-multi iterator stays one raw parameter (the form plain
# peewee sends, broken or not), and an empty collection is folded to 0 = 1 / 1 = 1.
TUPLE_RHS = {
    "list": lambda: [("a", 1), ("b", 2)],
    "tuple": lambda: (("a", 1), ("b", 2)),
    "set": lambda: {("a", 1)},
    "generator": lambda: (p for p in [("a", 1), ("b", 2)]),
    "empty_list": list,
    "empty_set": set,
    "map": lambda: map(tuple, [("a", 1)]),
    "dict_keys": lambda: {("a", 1): 0}.keys(),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", ["in_", "not_in"])
@pytest.mark.parametrize("statement", ["select", "update", "delete"])
@pytest.mark.parametrize("name", sorted(TUPLE_RHS))
def test_tuple_in_collection_of_tuples(db, Doc, mode, op, statement, name):
    def query():
        cond = getattr(peewee.Tuple(Doc.name, Doc.qty), op)(TUPLE_RHS[name]())
        if statement == "select":
            return Doc.select(Doc.id).where(cond)
        if statement == "update":
            return Doc.update(qty=1).where(cond)
        return Doc.delete().where(cond)

    assert _rufee(db, query, mode) == _peewee(db, query)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["map", "dict_keys"])
def test_tuple_in_non_multi_iterable_reaches_driver_as_caller_object(db, Doc, mode, name):
    rufee.configure(mode=mode)
    rhs = TUPLE_RHS[name]()
    _sql, params = db.get_sql_context().sql(Doc.select(Doc.id).where(peewee.Tuple(Doc.name, Doc.qty).in_(rhs))).query()
    assert params == [rhs] and params[0] is rhs


# --- 7. empty right-hand sides ----------------------------------------------

# Only multi types are folded to a constant; a dict is not one, so {} renders
# as a single parameter. Checked in every statement that takes a WHERE.
EMPTY = {
    "list": list,
    "tuple": tuple,
    "set": set,
    "frozenset": frozenset,
    "range": lambda: range(0),
    "generator": lambda: (x for x in ()),
    "dict": dict,
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", ["in_", "not_in"])
@pytest.mark.parametrize("statement", ["select", "update", "delete"])
@pytest.mark.parametrize("name", sorted(EMPTY))
def test_empty_right_hand_side(db, Doc, mode, op, statement, name):
    def query():
        cond = getattr(Doc.name, op)(EMPTY[name]())
        if statement == "select":
            return Doc.select(Doc.id).where(cond)
        if statement == "update":
            return Doc.update(qty=1).where(cond)
        return Doc.delete().where(cond)

    assert _rufee(db, query, mode) == _peewee(db, query)


def test_stats_reset_between_cases():
    # _rufee asserts on per-query counters; conftest resets them per test.
    assert rufee.stats.snapshot() == {k: 0 for k in _context._COUNTERS}
