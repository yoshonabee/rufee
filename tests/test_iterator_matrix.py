"""Every kind of iterable, in every value position, for every column type.

peewee's reading of a value depends on its position (see
``test_value_positions.py``) and, in operand positions, on its type: only
``peewee.multi_types`` are unpacked, so ``map``, ``zip``, ``filter``,
``iter()``, ``reversed()``, ``itertools.chain`` and dict views become a single
parameter there, which the column's ``db_value`` then converts (``str()`` for a
``CharField``; ``IntegerField`` tries ``int()`` and passes the object through
when that fails, leaving the driver to reject it).

The matrix below renders each (iterable, column, position) with plain peewee
first. rufee must produce the same SQL and parameters, or raise the same
exception type, in ``rust`` and in ``shadow`` mode. Every render builds fresh
iterables, because one-shot iterators cannot be rendered twice.

The execution tests at the end run some of the same shapes against sqlite in
``off``, ``rust`` and ``shadow`` mode and compare what the database returns or
stores.
"""

import datetime
import decimal
import itertools
import re

import peewee
import pytest
from peewee import SQL, Case, ValuesList, fn

import rufee

MODES = ["rust", "shadow"]

# --- iterables --------------------------------------------------------------

# name -> factory turning a list of items into that kind of iterable
ITERABLES = {
    "list": list,
    "tuple": tuple,
    "set": lambda items: set(items),
    "generator": lambda items: (x for x in items),
    "map": lambda items: map(lambda x: x, items),
    "zip": lambda items: zip(items),
    "filter": lambda items: filter(lambda x: True, items),
    "iter": lambda items: iter(items),
    "reversed": lambda items: reversed(items),
    "chain": lambda items: itertools.chain(items),
    "dict.keys()": lambda items: dict.fromkeys(items).keys(),
    "dict.values()": lambda items: dict(enumerate(items)).values(),
    "dict.items()": lambda items: dict(enumerate(items)).items(),
}

# Iterables that yield the items they were built from (dict.items() yields
# (index, item) pairs instead), for positions where the item shape matters.
SAME_ITEMS = sorted(set(ITERABLES) - {"zip", "dict.items()"})

# --- schema -----------------------------------------------------------------


@pytest.fixture
def models(db):
    class Owner(peewee.Model):
        name = peewee.CharField()

        class Meta:
            database = db
            table_name = "owner"

    class Row(peewee.Model):
        name = peewee.CharField(unique=True)
        qty = peewee.IntegerField(default=0)
        price = peewee.DecimalField(max_digits=10, decimal_places=2, null=True)
        created = peewee.DateTimeField(null=True)
        flag = peewee.BooleanField(null=True)
        owner = peewee.ForeignKeyField(Owner, null=True)
        blob = peewee.BlobField(null=True)
        raw = peewee.Field(null=True)  # no conversion at all

        class Meta:
            database = db
            table_name = "row"

    return Owner, Row


# column name -> two sample values of its type
SAMPLES = {
    "name": ["a", "b"],
    "qty": [1, 2],
    "price": [decimal.Decimal("1.50"), decimal.Decimal("2.50")],
    "created": [datetime.datetime(2026, 1, 1), datetime.datetime(2026, 1, 2)],
    "flag": [True, False],
    "owner": [1, 2],
    "blob": [b"x", b"y"],
    "raw": ["r1", "r2"],
}

# --- positions --------------------------------------------------------------
#
# Each builds a query from the model, the column, its two samples and an
# ``it(items)`` that wraps items in the iterable under test.


def _operand_in(M, f, s, it):
    return M.select(M.id).where(f.in_(it(s)))


def _operand_not_in(M, f, s, it):
    return M.select(M.id).where(f.not_in(it(s)))


def _operand_eq(M, f, s, it):
    return M.select(M.id).where(f == it(s))


def _operand_ne(M, f, s, it):
    return M.select(M.id).where(f != it(s))


def _operand_lt(M, f, s, it):
    return M.select(M.id).where(f < it(s))


def _operand_between(M, f, s, it):
    return M.select(M.id).where(f.between(it(s), it(s)))


def _operand_function_argument(M, f, s, it):
    return M.select(fn.COALESCE(f, it(s)).alias("x"))


def _operand_case_value(M, f, s, it):
    return M.select(Case(f, [(s[0], it(s))], None).alias("x"))


def _operand_case_condition(M, f, s, it):
    return M.select(Case(None, [(f == it(s), 1)], 0).alias("x"))


def _column_update(M, f, s, it):
    return M.update({f: it(s)})


def _column_insert(M, f, s, it):
    return M.insert({M.name: "n", f: it(s)})


def _column_insert_many_tuple(M, f, s, it):
    return M.insert_many([("n", it(s))], fields=[M.name, f])


def _column_on_conflict_update(M, f, s, it):
    return M.insert(name="n").on_conflict(conflict_target=[M.name], update={f: it(s)})


def _structural_case_branches(M, f, s, it):
    return M.select(Case(f, it([(s[0], 1), (s[1], 2)]), 0).alias("x"))


def _structural_sql_params(M, f, s, it):
    return M.select(M.id).where(SQL("1 IN (?, ?)", it(s)))


def _structural_values_list_rows(M, f, s, it):
    vl = ValuesList(it([(s[0],), (s[1],)]), columns=("v",), alias="vl")
    return peewee.Select([vl], [SQL("*")]).bind(M._meta.database)


def _structural_insert_rows(M, f, s, it):
    return M.insert_many(it([("n1", s[0]), ("n2", s[1])]), fields=[M.name, f])


def _structural_insert_fields(M, f, s, it):
    return M.insert_many([("n", s[0])], fields=it([M.name, f]))


POSITIONS = {fn_.__name__.lstrip("_"): fn_ for fn_ in [
    _operand_in, _operand_not_in, _operand_eq, _operand_ne, _operand_lt,
    _operand_between, _operand_function_argument, _operand_case_value,
    _operand_case_condition,
    _column_update, _column_insert, _column_insert_many_tuple,
    _column_on_conflict_update,
    _structural_case_branches, _structural_sql_params,
    _structural_values_list_rows, _structural_insert_rows,
    _structural_insert_fields,
]}

# --- oracle -----------------------------------------------------------------

_ADDRESS = re.compile(r" at 0x[0-9a-f]+")
_PLAIN = (str, int, float, bool, bytes, type(None), decimal.Decimal,
          datetime.datetime, datetime.date, datetime.time)


def _normalize(params):
    """Parameters comparable across two fresh queries.

    A single-parameter iterable that a column ``str()``s contains its address,
    which differs between objects. One that reaches the driver unconverted is
    compared by type, so a rufee stand-in leaking into the parameters (a
    different type) is caught.
    """
    out = []
    for p in params:
        if isinstance(p, memoryview):
            p = bytes(p)
        if isinstance(p, str):
            p = _ADDRESS.sub(" at 0x", p)
        elif not isinstance(p, _PLAIN):
            p = ("object", type(p).__name__)
        out.append(p)
    return out


def _outcome(db, build):
    try:
        sql, params = db.get_sql_context().sql(build()).query()
    except Exception as exc:  # noqa: BLE001 - the exception type is the outcome
        return ("raises", type(exc))
    return (sql, _normalize(params))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("position", list(POSITIONS))
@pytest.mark.parametrize("column", list(SAMPLES))
@pytest.mark.parametrize("iterable", list(ITERABLES))
def test_matrix_matches_peewee(db, models, mode, position, column, iterable):
    _, M = models
    f = getattr(M, column)
    s = SAMPLES[column]
    it = ITERABLES[iterable]

    def build():
        return POSITIONS[position](M, f, list(s), it)

    rufee.configure(mode="off")
    expected = _outcome(db, build)
    rufee.configure(mode=mode)
    rufee.stats.reset()
    assert _outcome(db, build) == expected
    assert rufee.stats.errors == 0
    if mode == "shadow" and expected[0] != "raises":
        assert rufee.stats.shadow + rufee.stats.fallback == 1
        assert rufee.stats.mismatch == 0


def test_matrix_covers_both_sides_of_multi_types():
    unpacked = {name for name, it in ITERABLES.items()
                if isinstance(it(["a"]), peewee.multi_types)}
    assert unpacked == {"list", "tuple", "set", "generator"}


# --- executed against sqlite ------------------------------------------------

EXEC_MODES = ["off", "rust", "shadow"]


@pytest.fixture
def filled(db, models):
    Owner, Row = models
    db.connect()
    db.create_tables([Owner, Row])
    Row.insert_many([{"name": "a", "qty": 1}, {"name": "b", "qty": 2}]).execute()
    return Row


def _with_mode(mode, action):
    rufee.configure(mode=mode)
    rufee.stats.reset()
    try:
        return action()
    finally:
        assert rufee.stats.mismatch == 0
        assert rufee.stats.errors == 0


def _query_outcome(action):
    try:
        return ("rows", action())
    except Exception as exc:  # noqa: BLE001 - the exception type is the outcome
        return ("raises", type(exc))


@pytest.mark.parametrize("mode", ["rust", "shadow"])
@pytest.mark.parametrize("iterable", list(ITERABLES))
def test_exec_in_returns_what_peewee_returns(filled, mode, iterable):
    # Unpacked iterables match both rows. map / zip / filter / iter / dict
    # views are one parameter, rendered "IN ?": sqlite rejects that syntax
    # (MySQL would accept "IN '<map object ...>'" and match nothing). Either
    # way the outcome is the same with or without rufee.
    Row = filled
    it = ITERABLES[iterable]

    def run():
        return sorted(r.name for r in Row.select().where(Row.name.in_(it(["a", "b"]))))

    rufee.configure(mode="off")
    expected = _query_outcome(run)
    unpacked = isinstance(it(["a"]), peewee.multi_types)
    assert expected == (("rows", ["a", "b"]) if unpacked else ("raises", peewee.OperationalError))
    assert _with_mode(mode, lambda: _query_outcome(run)) == expected


@pytest.mark.parametrize("mode", EXEC_MODES)
@pytest.mark.parametrize("iterable", list(ITERABLES))
def test_exec_update_stores_the_same_value(filled, mode, iterable):
    # A column value is never unpacked: CharField stores str() of whatever it
    # is given, list or iterator, identically with or without rufee.
    Row = filled
    it = ITERABLES[iterable]
    rufee.configure(mode="off")
    Row.update(name=it(["x"])).where(Row.qty == 1).execute()
    expected = _ADDRESS.sub(" at 0x", Row.get(Row.qty == 1).name)
    Row.update(name="a").where(Row.qty == 1).execute()

    _with_mode(mode, lambda: Row.update(name=it(["x"])).where(Row.qty == 1).execute())
    assert _ADDRESS.sub(" at 0x", Row.get(Row.qty == 1).name) == expected


@pytest.mark.parametrize("mode", EXEC_MODES)
@pytest.mark.parametrize("iterable", SAME_ITEMS)
def test_exec_case_branches_from_any_iterable(filled, mode, iterable):
    # Structural position: every iterable is read, one-shot ones included.
    Row = filled
    it = ITERABLES[iterable]
    _with_mode(mode, lambda: Row.update(
        qty=Row.qty + Case(Row.name, it([("a", 10), ("b", 20)]), 0)).execute())
    assert {r.name: r.qty for r in Row.select()} == {"a": 11, "b": 22}


@pytest.mark.parametrize("mode", EXEC_MODES)
@pytest.mark.parametrize("iterable", SAME_ITEMS)
def test_exec_insert_rows_from_any_iterable(filled, mode, iterable):
    Row = filled
    it = ITERABLES[iterable]
    _with_mode(mode, lambda: Row.insert_many(
        it([("c", 3), ("d", 4)]), fields=[Row.name, Row.qty]).execute())
    assert sorted((r.name, r.qty) for r in Row.select()) == [
        ("a", 1), ("b", 2), ("c", 3), ("d", 4)]


@pytest.mark.parametrize("mode", EXEC_MODES)
def test_exec_insert_rows_from_zip_of_columns(filled, mode):
    Row = filled
    _with_mode(mode, lambda: Row.insert_many(
        zip(["c", "d"], [3, 4]), fields=[Row.name, Row.qty]).execute())
    assert sorted((r.name, r.qty) for r in Row.select()) == [
        ("a", 1), ("b", 2), ("c", 3), ("d", 4)]


@pytest.mark.parametrize("mode", ["rust", "shadow"])
@pytest.mark.parametrize("iterable", ["map", "zip", "filter", "iter", "dict.keys()"])
def test_exec_integer_column_with_single_parameter_iterator(filled, mode, iterable):
    # IntegerField.adapt() tries int() and, on TypeError, passes the object
    # through unchanged; the driver then refuses to bind it. The query fails
    # at the database the same way with or without rufee, and nothing changes.
    Row = filled
    it = ITERABLES[iterable]

    def run():
        return [r.qty for r in Row.select().where(Row.qty == it([1]))]

    rufee.configure(mode="off")
    expected = _query_outcome(run)
    assert expected[0] == "raises"
    assert _with_mode(mode, lambda: _query_outcome(run)) == expected
    assert sorted(r.qty for r in Row.select()) == [1, 2]


# --- rust mode: fallback after Rust consumed one-shot input -----------------


class _DeclinedNode(peewee.ColumnBase):
    """A user-defined node: Rust declines it and the query falls back."""

    def __sql__(self, ctx):
        return ctx.literal("1")


def test_rust_fallback_after_consuming_a_generator(db, models):
    # Rust renders the CASE branches (consuming the generator), then declines
    # the custom node; peewee's fallback must still see both branches.
    _, Row = models

    def build():
        branches = ((k, 1) for k in "ab")
        return Row.select(Case(Row.name, branches, 0).alias("x"), _DeclinedNode().alias("c"))

    rufee.configure(mode="off")
    expected = _outcome(db, build)
    rufee.configure(mode="rust")
    rufee.stats.reset()
    assert _outcome(db, build) == expected
    assert rufee.stats.fallback == 1


def test_shadow_fallback_after_consuming_a_generator(db, models):
    # Shadow mode renders peewee first, so the same query is right there.
    _, Row = models

    def build():
        branches = ((k, 1) for k in "ab")
        return Row.select(Case(Row.name, branches, 0).alias("x"), _DeclinedNode().alias("c"))

    rufee.configure(mode="off")
    expected = _outcome(db, build)
    rufee.configure(mode="shadow")
    rufee.stats.reset()
    assert _outcome(db, build) == expected
    assert rufee.stats.fallback == 1
