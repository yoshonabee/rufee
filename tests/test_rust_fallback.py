"""Rust mode: one-shot input survives a fallback, and NodeList input is checked.

When Rust reads a one-shot iterator and then declines a later node (or
raises), the whole query falls back to peewee. Rust attaches the items it read
to the exception, and the fallback hands them to peewee through stand-ins, so
peewee renders the query as if Rust had never tried. These tests put a node
Rust declines after each kind of one-shot input and compare with plain peewee.

The second half checks the NodeList positions (``len(nodes)`` then
``nodes[i]`` in peewee): Rust must refuse what peewee refuses there instead of
rendering it, and must not consume an iterator doing so.
"""

import re
import threading

import peewee
import pytest
from peewee import SQL, Case, ValuesList, fn

import rufee
from rufee import _context, _native

_ADDRESS = re.compile(r" at 0x[0-9a-f]+")


class Declined(peewee.ColumnBase):
    """A user-defined node: Rust declines it, so the query falls back."""

    def __sql__(self, ctx):
        return ctx.literal("1")


def _normalize(params):
    out = []
    for p in params:
        if isinstance(p, str):
            p = _ADDRESS.sub(" at 0x", p)
        elif not isinstance(p, (int, float, bool, bytes, type(None))):
            p = ("object", type(p).__name__)
        out.append(p)
    return out


def _outcome(db, query):
    try:
        sql, params = db.get_sql_context().sql(query).query()
    except Exception as exc:  # noqa: BLE001 - the exception type is the outcome
        return ("raises", type(exc))
    return (sql, _normalize(params))


def _compare(db, build, mode="rust"):
    rufee.configure(mode="off")
    expected = _outcome(db, build())
    rufee.configure(mode=mode)
    rufee.stats.reset()
    got = _outcome(db, build())
    assert got == expected
    return expected


@pytest.fixture
def Row(db):
    class Row(peewee.Model):
        name = peewee.CharField()
        qty = peewee.IntegerField(default=0)

        class Meta:
            database = db
            table_name = "row"

    return Row


def _gen(items):
    return (x for x in items)


# --- one-shot input, then a declined node -----------------------------------

ONE_SHOT = {
    "case_branches_generator": lambda R: R.select(
        Case(R.name, _gen([("a", 1), ("b", 2)]), 0).alias("x"), Declined().alias("d")),
    "case_branches_map": lambda R: R.select(
        Case(R.name, map(tuple, [("a", 1), ("b", 2)]), 0).alias("x"), Declined().alias("d")),
    "case_branches_zip": lambda R: R.select(
        Case(R.name, zip("ab", (1, 2)), 0).alias("x"), Declined().alias("d")),
    "case_then_generator": lambda R: R.select(
        Case(R.name, [("a", _gen([1, 2]))], 0).alias("x"), Declined().alias("d")),
    "function_argument_generator": lambda R: R.select(
        fn.COALESCE(R.qty, _gen([1, 2])).alias("x"), Declined().alias("d")),
    "comparison_operand_generator": lambda R: R.select(R.id, Declined().alias("d")).where(
        R.qty == _gen([1, 2])),
    "sql_params_generator": lambda R: R.select(R.id, Declined().alias("d")).where(
        SQL("qty IN (?, ?)", _gen([1, 2]))),
    "sql_params_iter": lambda R: R.select(R.id, Declined().alias("d")).where(
        SQL("qty IN (?, ?)", iter([1, 2]))),
    "values_list_rows": lambda R: peewee.Select(
        [ValuesList(_gen([(1,), (2,)]), columns=("v",), alias="vl")],
        [SQL("*"), Declined()]).bind(R._meta.database),
    "values_list_columns": lambda R: peewee.Select(
        [ValuesList([(1, "a")], columns=_gen(["n", "k"]), alias="vl")],
        [SQL("*"), Declined()]).bind(R._meta.database),
    "in_probe_sql_generator": lambda R: R.select(R.id, Declined().alias("d")).where(
        R.qty.in_(SQL("(?, ?)", _gen([1, 2])))),
    "subquery_case_generator": lambda R: R.select(R.id).where(
        R.id.in_(R.select(R.id).where(Case(R.name, _gen([("a", 1)]), 0) == Declined()))),
    "insert_rows_generator": lambda R: R.insert_many(
        _gen([("a", 1), ("b", 2)]), fields=[R.name, R.qty]).returning(R.id, Declined()),
    "insert_rows_map_of_dicts": lambda R: R.insert_many(
        map(dict, [{"name": "a"}, {"name": "b"}])).returning(R.id, Declined()),
    "insert_fields_generator": lambda R: R.insert_many(
        [("a", 1)], fields=_gen([R.name, R.qty])).returning(R.id, Declined()),
    "update_case_generator": lambda R: R.update(
        qty=R.qty + Case(R.name, _gen([("a", 1)]), 0)).where(R.id == Declined()),
}


@pytest.mark.parametrize("name", list(ONE_SHOT))
def test_fallback_sees_one_shot_input_rust_read(db, Row, name):
    expected = _compare(db, lambda: ONE_SHOT[name](Row))
    if expected[0] != "raises":
        assert rufee.stats.fallback == 1
        assert rufee.stats.errors == 0


@pytest.mark.parametrize("name", list(ONE_SHOT))
def test_shadow_with_declined_node_matches_peewee(db, Row, name):
    _compare(db, lambda: ONE_SHOT[name](Row), mode="shadow")


def test_fallback_counts_the_iterators_given_back(db, Row):
    rufee.configure(mode="rust")
    q = Row.select(Case(Row.name, _gen([("a", 1)]), 0).alias("x"),
                   Case(Row.name, _gen([("b", 2)]), 0).alias("y"),
                   Declined().alias("d"))
    db.get_sql_context().sql(q).query()
    assert rufee.stats.fallback == 1
    assert rufee.stats.iterators_replayed == 2


def test_fallback_restores_the_original_iterator(db, Row):
    rufee.configure(mode="rust")
    branches = _gen([("a", 1), ("b", 2)])
    case = Case(Row.name, branches, 0)
    sql, params = db.get_sql_context().sql(Row.select(case.alias("x"), Declined())).query()
    assert params == ["a", 1, "b", 2, 0]
    assert case.expression_tuples is branches
    assert next(branches, None) is None  # consumed, as peewee leaves it


def test_fallback_restores_tuples_holding_the_iterator(db, Row):
    rufee.configure(mode="rust")
    func = fn.COALESCE(Row.qty, _gen([1, 2]))
    arguments = func.arguments
    sql, params = db.get_sql_context().sql(Row.select(func.alias("x"), Declined())).query()
    assert params == [1, 2]
    assert func.arguments is arguments


def test_fallback_shared_iterator_goes_where_peewee_puts_it(db, Row):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        return (Row.select(Case(Row.name, g, 0).alias("x"), Declined().alias("d"))
                .order_by(Case(Row.name, g, 0)))
    expected = _compare(db, build)
    assert expected[0].count("WHEN") == 2  # all items in the SELECT, none in ORDER BY


def test_fallback_after_rust_error_gives_input_back(db, Row):
    # zip of (value, result) pairs yields 1-tuples: Rust raises ValueError on
    # the first, after reading them all; peewee must see them all and raise
    # its own ValueError, not render an empty CASE.
    rufee.configure(mode="rust")
    q = Row.select(Case(Row.name, zip([("a", 1), ("b", 2)]), 0))
    with pytest.raises(ValueError):
        db.get_sql_context().sql(q).query()
    assert rufee.stats.rejected == 1


def test_strict_mode_raises_with_the_consumed_items(db, Row):
    rufee.configure(mode="rust", fallback=False)
    branches = _gen([("a", 1), ("b", 2)])
    with pytest.raises(rufee.Unsupported) as info:
        db.get_sql_context().sql(Row.select(Case(Row.name, branches, 0), Declined())).query()
    [(iterator, read)] = getattr(info.value, _native.CONSUMED_ATTR)
    assert iterator is branches
    assert read == (("a", 1), ("b", 2))


def test_no_consumed_attribute_without_one_shot_input(db, Row):
    rufee.configure(mode="rust", fallback=False)
    with pytest.raises(rufee.Unsupported) as info:
        db.get_sql_context().sql(Row.select(Case(Row.name, [("a", 1)], 0), Declined())).query()
    assert not hasattr(info.value, _native.CONSUMED_ATTR)


def test_fallback_executes_the_full_update(db, Row):
    db.connect()
    db.create_tables([Row])
    Row.insert_many([{"name": "a"}, {"name": "b"}]).execute()
    rufee.configure(mode="rust")
    (Row.update(qty=Row.qty + Case(Row.name, _gen([("a", 1), ("b", 2)]), 0))
        .where(Declined() == 1)  # "1 = 1": every row, and Rust declines it
        .execute())
    assert {r.name: r.qty for r in Row.select()} == {"a": 1, "b": 2}
    assert rufee.stats.fallback == 1


def test_fallback_executes_every_insert_row(db, Row):
    db.connect()
    db.create_tables([Row])
    rufee.configure(mode="rust")
    q = Row.insert_many(_gen([("a", 1), ("b", 2), ("c", 3)]), fields=[Row.name, Row.qty])
    q = q.on_conflict_ignore().returning(Row.id, Declined())
    list(q.execute())
    assert sorted((r.name, r.qty) for r in Row.select()) == [("a", 1), ("b", 2), ("c", 3)]


def test_fallback_with_one_query_in_many_threads(db, Row):
    # Sharing a one-shot iterator between threads is a caller bug: one render
    # gets the items. The fallback must not leave a stand-in in the query.
    rufee.configure(mode="rust")
    branches = _gen([("a", 1), ("b", 2)])
    case = Case(Row.name, branches, 0)
    query = Row.select(case.alias("x"), Declined().alias("d"))
    outcomes = []
    barrier = threading.Barrier(8)

    def render():
        barrier.wait()
        for _ in range(50):
            outcomes.append(_outcome(db, query))

    threads = [threading.Thread(target=render) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len([o for o in outcomes if "WHEN" in o[0]]) == 1
    assert case.expression_tuples is branches


# --- NodeList positions: len(nodes), then nodes[i] ---------------------------

NODE_LISTS = {
    "select_columns_generator": lambda R: peewee.Select(
        [R._meta.table], _gen([R.id, R.name])),
    "select_columns_set": lambda R: peewee.Select([R._meta.table], {R.id}),
    "order_by_generator": lambda R: _set(R.select(R.id), "_order_by", _gen([R.id])),
    "group_by_map": lambda R: _set(R.select(R.id), "_group_by", map(lambda f: f, [R.id])),
    "returning_generator": lambda R: _set(R.update(qty=1), "_returning", _gen([R.id])),
    "node_list_generator": lambda R: R.select(peewee.NodeList(_gen([SQL("1"), SQL("2")]))),
    "enclosed_node_list_iter": lambda R: R.select(peewee.EnclosedNodeList(iter([SQL("1")]))),
    "tuple_from_map": lambda R: R.select(R.id).where(
        peewee.Tuple(*map(lambda v: v, [R.id, R.qty])) == peewee.Tuple(1, 2)),
    "values_list_row_generator": lambda R: peewee.Select(
        [ValuesList([_gen([1, 2])], alias="vl")], [SQL("*")]).bind(R._meta.database),
    "values_list_row_set": lambda R: peewee.Select(
        [ValuesList([{1}], alias="vl")], [SQL("*")]).bind(R._meta.database),
    "function_arguments_generator": lambda R: R.select(
        peewee.Function("COALESCE", _gen([R.qty, 0])).alias("x")),
    "function_arguments_set_of_one": lambda R: R.select(
        peewee.Function("COALESCE", {R.qty}).alias("x")),
    "function_arguments_set_of_two": lambda R: R.select(
        peewee.Function("COALESCE", {R.qty, 0}).alias("x")),
    "cte_list_generator": lambda R: _set(
        R.select(R.id), "_cte_list", _gen([R.select(R.id).cte("c")])),
    "distinct_on_generator": lambda R: _set(R.select(R.id), "_distinct", _gen([R.id])),
    "for_update_of_generator": lambda R: R.select(R.id).for_update(of=_gen([R])),
}


def _set(query, attr, value):
    setattr(query, attr, value)
    return query


@pytest.mark.parametrize("mode", ["rust", "shadow"])
@pytest.mark.parametrize("name", list(NODE_LISTS))
def test_node_list_positions_match_peewee(db, Row, mode, name):
    _compare(db, lambda: NODE_LISTS[name](Row), mode=mode)
    assert rufee.stats.errors == 0


def test_node_list_refusal_does_not_consume(db, Row):
    rufee.configure(mode="rust", fallback=False)
    columns = _gen([Row.id])
    with pytest.raises(TypeError):
        db.get_sql_context().sql(peewee.Select([Row._meta.table], columns)).query()
    assert next(columns) is Row.id  # Rust checked len() and stopped there


def test_consumed_attr_is_exported():
    assert _native.CONSUMED_ATTR == "_rufee_consumed"
    assert _context._native is _native
