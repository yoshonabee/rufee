"""Shadow mode renders peewee first and replays one-shot iterators to Rust.

peewee iterates several inputs while it renders (``Case`` branches,
``ValuesList`` rows, ``SQL`` params, insert rows and columns, and any generator
in a node position, which it wraps in an unpacking ``Value``). Shadow mode
renders every query twice, so without replay the second render would see those
iterators empty. These tests pin down that the executed SQL is exactly what
peewee alone renders, that Rust sees the same input, and that the query is
left as peewee alone would leave it.
"""

import logging
from collections import namedtuple

import peewee
import pytest

import rufee
from rufee import _context


def _render(db, query):
    return db.get_sql_context().sql(query).query()


def _render_off(db, query):
    rufee.configure(mode="off")
    try:
        return _render(db, query)
    finally:
        rufee.configure(mode="shadow")


def _records(caplog, message):
    return [r for r in caplog.records if r.name == "rufee" and r.getMessage() == message]


@pytest.fixture
def Counter(db):
    class Counter(peewee.Model):
        key = peewee.CharField(unique=True)
        cnt = peewee.IntegerField(default=0)
        status = peewee.CharField(default="new")

        class Meta:
            database = db
            table_name = "counter"

    db.connect()
    db.create_tables([Counter])
    Counter.insert_many([{"key": k} for k in "abcd"]).execute()
    return Counter


# --- every place peewee iterates its input while rendering ------------------
#
# Each factory builds a fresh query from fresh iterators, so the same query can
# be rendered once without rufee (the expected output) and once in shadow mode.


def _case_update_generator(C):
    counts = {"a": 2, "b": 5}
    return C.update(cnt=C.cnt + peewee.Case(C.key, ((k, n) for k, n in counts.items()), 0)
                    ).where(C.key.in_(list(counts)))


def _case_order_by_generator(C):
    rank = {"new": 0, "done": 1}
    return C.select(C.key).order_by(
        C.cnt.desc(),
        peewee.Case(None, ((C.status == s, i) for s, i in rank.items())).desc())


def _case_map(C):
    return C.select(peewee.Case(C.key, map(lambda k: (k, 1), "ab"), 0).alias("x"))


def _case_zip(C):
    return C.select(peewee.Case(C.key, zip("ab", (1, 2)), 0).alias("x"))


def _case_iter(C):
    return C.select(peewee.Case(C.key, iter([("a", 1)]), 0).alias("x"))


def _case_in_subquery(C):
    inner = C.select(C.id).order_by(peewee.Case(C.key, ((k, 0) for k in "a"), 1))
    return C.select().where(C.id.in_(inner.limit(2)))


def _case_branch_value_generator(C):
    # A generator as a THEN value: peewee wraps it in an unpacking Value.
    return C.select(peewee.Case(C.key, [("a", (v for v in (1, 2)))], 0).alias("x"))


def _values_list_rows_generator(C):
    vl = peewee.ValuesList(((i, f"k{i}") for i in range(3)), columns=("n", "k"), alias="v")
    return peewee.Select([vl], [peewee.SQL("*")]).bind(C._meta.database)


def _values_list_columns_generator(C):
    vl = peewee.ValuesList([(1, "a")], columns=(c for c in ("n", "k")), alias="v")
    return peewee.Select([vl], [peewee.SQL("*")]).bind(C._meta.database)


def _sql_params_generator(C):
    return C.select().where(peewee.SQL("key IN (?, ?)", (k for k in "ab")))


def _function_argument_generator(C):
    # Raw generator inside Function.arguments (a tuple): rebuilt around the stand-in.
    return C.select(peewee.fn.COALESCE(C.cnt, (v for v in (7,))).alias("x"))


def _expression_rhs_generator(C):
    return C.select().where(C.cnt == (v for v in (3,)))


def _limit_generator(C):
    return C.select().limit((v for v in (2,)))


def _insert_rows_generator(C):
    return C.insert_many(({"key": f"g{i}", "cnt": i} for i in range(3)))


def _insert_rows_map(C):
    return C.insert_many(map(lambda i: {"key": f"m{i}", "cnt": i}, range(2)))


def _insert_fields_generator(C):
    return C.insert_many([("z1", 1), ("z2", 2)], fields=(f for f in (C.key, C.cnt)))


def _on_conflict_case_generator(C):
    return (C.insert(key="a", cnt=1)
            .on_conflict(conflict_target=[C.key],
                         update={C.cnt: peewee.Case(C.key, ((k, 9) for k in "a"), 0)}))


def _two_case_generators_in_update(C):
    # Two independent generators in one SET dict; the second Case falls back
    # to the column itself, so unmatched rows keep their value.
    return C.update({
        C.cnt: peewee.Case(C.key, ((k, n) for k, n in {"a": 1, "b": 2}.items()), C.cnt),
        C.status: peewee.Case(C.key, ((k, "done") for k in "a"), C.status),
    }).where(C.key.in_(["a", "b"]))


def _case_where_predicate_generator(C):
    return C.select(C.key).where(peewee.Case(None, ((C.key == k, C.cnt >= 0) for k in "ab"), False))


def _case_in_aggregate_generator(C):
    return C.select(peewee.fn.SUM(peewee.Case(None, ((C.key == k, 1) for k in "abc"), 0)).alias("n"))


ITERATOR_QUERIES = [
    _case_update_generator,
    _case_order_by_generator,
    _case_map,
    _case_zip,
    _case_iter,
    _case_in_subquery,
    _case_branch_value_generator,
    _values_list_rows_generator,
    _values_list_columns_generator,
    _sql_params_generator,
    _function_argument_generator,
    _expression_rhs_generator,
    _limit_generator,
    _insert_rows_generator,
    _insert_rows_map,
    _insert_fields_generator,
    _on_conflict_case_generator,
    _two_case_generators_in_update,
    _case_where_predicate_generator,
    _case_in_aggregate_generator,
]


@pytest.mark.parametrize("make", ITERATOR_QUERIES, ids=lambda f: f.__name__.lstrip("_"))
def test_shadow_renders_iterator_queries_like_peewee(db, Counter, make, caplog):
    expected = _render_off(db, make(Counter))
    assert "CASE  END" not in expected[0]
    rufee.configure(mode="shadow")
    with caplog.at_level(logging.WARNING, logger="rufee"):
        assert _render(db, make(Counter)) == expected
    assert _records(caplog, "rufee: shadow mismatch") == []
    assert _records(caplog, "rufee: renderer error") == []
    assert rufee.stats.shadow == 1
    assert rufee.stats.mismatch == 0
    assert rufee.stats.iterators_replayed >= 1


@pytest.mark.parametrize("make", ITERATOR_QUERIES, ids=lambda f: f.__name__.lstrip("_"))
def test_rust_mode_renders_iterator_queries_like_peewee(db, Counter, make):
    expected = _render_off(db, make(Counter))
    rufee.configure(mode="rust")
    assert _render(db, make(Counter)) == expected


def test_shadow_executes_case_update_with_generator(db, Counter):
    # The shape that lost every row's increment: CASE with no WHEN is a syntax
    # error on MySQL, and on sqlite the UPDATE would not apply the counts.
    rufee.configure(mode="shadow")
    _case_update_generator(Counter).execute()
    assert {c.key: c.cnt for c in Counter.select()} == {"a": 2, "b": 5, "c": 0, "d": 0}
    assert rufee.stats.mismatch == 0


def test_shadow_executes_order_by_case_with_generator(db, Counter):
    rufee.configure(mode="shadow")
    Counter.update(status="done").where(Counter.key == "c").execute()
    rufee.stats.reset()
    assert [c.key for c in _case_order_by_generator(Counter)][0] == "c"
    assert rufee.stats.mismatch == 0


@pytest.mark.parametrize("mode", ["rust", "shadow"])
def test_insert_fields_generator_writes_rows(db, Counter, mode):
    rufee.configure(mode=mode)
    _insert_fields_generator(Counter).execute()
    assert Counter.get(Counter.key == "z2").cnt == 2
    assert rufee.stats.mismatch == 0


# --- the query is left as peewee alone leaves it ----------------------------


def test_shadow_restores_the_original_iterator(db, Counter):
    rufee.configure(mode="shadow")
    pairs = ((k, 1) for k in "ab")
    case = peewee.Case(Counter.key, pairs, 0)
    _render(db, Counter.select(case))
    # The same generator object, consumed by the one render that ran, as
    # without rufee; a second render sees it empty in every mode.
    assert case.expression_tuples is pairs
    assert next(pairs, None) is None


def test_shadow_restores_rebuilt_tuples(db, Counter):
    rufee.configure(mode="shadow")
    func = peewee.fn.COALESCE(Counter.cnt, (v for v in (7,)))
    arguments = func.arguments
    _render(db, Counter.select(func))
    assert func.arguments is arguments


def test_shadow_restores_iterators_when_peewee_raises(db, Counter, monkeypatch):
    rufee.configure(mode="shadow")
    monkeypatch.setattr(_context._native, "render",
                        lambda *a, **k: pytest.fail("Rust render after peewee raised"))
    rows = iter([])  # no rows to insert
    q = Counter.insert_many(rows)
    with pytest.raises(peewee.Insert.DefaultValuesException):
        _render(db, q)
    assert q._insert is rows
    assert rufee.stats.rejected == 1
    assert rufee.stats.shadow == 0


def test_shadow_restores_iterators_when_rust_declines(db, Counter, monkeypatch):
    rufee.configure(mode="shadow")
    expected = _render_off(db, _case_update_generator(Counter))
    rufee.configure(mode="shadow")

    def decline(query, *args):
        # Rust may consume the replayed input before it declines.
        list(query._update[Counter.cnt].rhs.expression_tuples)
        raise rufee.Unsupported("forced by test")

    monkeypatch.setattr(_context._native, "render", decline)
    q = _case_update_generator(Counter)
    case = q._update[Counter.cnt].rhs
    original = case.expression_tuples
    assert _render(db, q) == expected
    assert case.expression_tuples is original
    assert rufee.stats.fallback == 1
    assert rufee.stats.shadow == 0


# --- iterators that are parameters are passed through untouched -------------


def test_shadow_leaves_iterator_parameters_alone(db, Counter):
    # map is not a generator: peewee does not unpack it and hands the object
    # itself to the driver. Shadow mode must hand over that same object.
    rufee.configure(mode="shadow")
    m = map(str, [1, 2])
    q = Counter.select().where(Counter.key.in_(m))
    expected_sql = _render_off(db, Counter.select().where(Counter.key.in_(map(str, [1]))))[0]
    sql, params = _render(db, q)
    assert sql == expected_sql
    assert params == [str(m)]  # CharField.db_value str()s it, exactly as peewee does
    assert next(m) == "1"      # never iterated
    assert rufee.stats.iterators_replayed == 0


def test_shadow_leaves_update_values_alone(db, Counter):
    rufee.configure(mode="shadow")
    z = zip("a", "b")
    q = Counter.update(status=z)
    sql, params = _render(db, q)
    assert params == [str(z)]
    assert q._update[Counter.status] is z
    assert next(z) == ("a", "b")
    assert rufee.stats.iterators_replayed == 0


def test_shadow_unwraps_a_raw_iterator_parameter(db, Counter):
    # A non-generator iterator in a node position is a single parameter; the
    # executed params carry the caller's object, not rufee's stand-in.
    rufee.configure(mode="shadow")
    it = iter([1])
    q = Counter.select().where(peewee.Value(it, unpack=False) == Counter.cnt)
    sql, params = _render(db, q)
    assert params[0] is it


def test_shadow_insert_row_cells_are_parameters(db, Counter):
    rufee.configure(mode="shadow")
    Row = namedtuple("Row", "key cnt")
    q = Counter.insert_many([Row("n1", 1), Row("n2", 2)], fields=[Counter.key, Counter.cnt])
    assert _render(db, q) == _render_off(
        db, Counter.insert_many([Row("n1", 1), Row("n2", 2)], fields=[Counter.key, Counter.cnt]))
    assert rufee.stats.iterators_replayed == 0


# --- render order and accounting --------------------------------------------


def test_shadow_executes_peewee_render_not_rust(db, Counter, monkeypatch):
    rufee.configure(mode="shadow")
    monkeypatch.setattr(_context._native, "render", lambda *a, **k: ("SELECT wrong", []))
    q = Counter.select().where(Counter.key == "a")
    assert _render(db, q) == _render_off(db, q)
    assert rufee.stats.mismatch == rufee.stats.mismatch_sql == 1


def test_shadow_renders_peewee_first(db, Counter, monkeypatch):
    order = []
    real_render = _context._native.render
    real_reference = _context._reference_render

    def rust(*args):
        order.append("rust")
        return real_render(*args)

    def reference(*args):
        order.append("peewee")
        return real_reference(*args)

    rufee.configure(mode="shadow")
    monkeypatch.setattr(_context._native, "render", rust)
    monkeypatch.setattr(_context, "_reference_render", reference)
    _render(db, Counter.select())
    assert order == ["peewee", "rust"]


def test_shadow_rust_error_returns_peewee_render(db, Counter, monkeypatch, caplog):
    rufee.configure(mode="shadow")

    def boom(*args):
        raise RuntimeError("rust exploded")

    monkeypatch.setattr(_context._native, "render", boom)
    q = _case_update_generator(Counter)
    expected = _render_off(db, _case_update_generator(Counter))
    rufee.configure(mode="shadow")
    with caplog.at_level(logging.WARNING, logger="rufee"):
        assert _render(db, q) == expected
    assert len(_records(caplog, "rufee: renderer error")) == 1
    assert rufee.stats.errors == rufee.stats.fallback == 1
    assert rufee.stats.fallback_ns > 0
    assert rufee.stats.shadow == 0


def test_shadow_strict_raises_rust_failures(db, Counter, monkeypatch):
    rufee.configure(mode="shadow", fallback=False)

    def decline(*args):
        raise rufee.Unsupported("forced by test")

    monkeypatch.setattr(_context._native, "render", decline)
    q = _case_update_generator(Counter)
    original = q._update[Counter.cnt].rhs.expression_tuples
    with pytest.raises(rufee.Unsupported):
        _render(db, q)
    assert q._update[Counter.cnt].rhs.expression_tuples is original


def test_shadow_counts_replayed_iterators(db, Counter):
    rufee.configure(mode="shadow")
    case_a = peewee.Case(Counter.key, ((k, 1) for k in "a"), 0)
    case_b = peewee.Case(Counter.key, ((k, 2) for k in "b"), 0)
    _render(db, Counter.select(case_a.alias("a"), case_b.alias("b")))
    assert rufee.stats.iterators_replayed == 2


def test_shadow_shared_node_is_walked_once(db, Counter):
    rufee.configure(mode="shadow")
    case = peewee.Case(Counter.key, ((k, 1) for k in "ab"), 0)
    q = Counter.select(case.alias("x")).order_by(case)
    expected = _render_off(db, Counter.select(
        peewee.Case(Counter.key, [("a", 1), ("b", 1)], 0).alias("x")).order_by(
        peewee.Case(Counter.key, [("a", 1), ("b", 1)], 0)))
    # peewee consumes the generator in the first of the two places it is
    # rendered; shadow mode reproduces that, it does not "fix" the query.
    off = _render_off(db, Counter.select(
        (c := peewee.Case(Counter.key, ((k, 1) for k in "ab"), 0)).alias("x")).order_by(c))
    assert off != expected
    assert _render(db, q) == off
    assert rufee.stats.iterators_replayed == 1
    assert rufee.stats.mismatch == 0


# --- generated queries with one-shot input ----------------------------------
#
# The differential suite renders each generated query twice, so its queries
# hold lists. Here the same strategies are rendered once by peewee, then every
# list peewee iterates while rendering is swapped for a one-shot iterator and
# the query is rendered in shadow mode: the output must be identical and Rust
# must agree with it.

from hypothesis import assume, event, given, strategies as st  # noqa: E402

import test_differential as diff  # noqa: E402

_ONE_SHOT = {
    "generator": lambda items: (x for x in items),
    "iter": iter,
    "map": lambda items: map(lambda x: x, items),
}


def _one_shot(node, make, seen=None):
    """Replace, in place, the lists peewee consumes while rendering ``node``."""
    seen = set() if seen is None else seen
    if not isinstance(node, peewee.Node) or isinstance(node, _context._LEAF_NODES):
        return 0
    if id(node) in seen:
        return 0
    seen.add(id(node))
    swapped = 0
    attrs = getattr(node, "__dict__", None) or {}
    targets = []
    if isinstance(node, peewee.Case):
        targets.append("expression_tuples")
    elif isinstance(node, peewee.ValuesList):
        targets += ["_values", "_columns"]
    elif isinstance(node, peewee.SQL):
        targets.append("params")
    elif isinstance(node, peewee.Insert) and node._query_type == peewee.Insert.MULTI:
        targets += ["_insert", "_columns"]
    for name in targets:
        value = attrs.get(name)
        if isinstance(value, (list, tuple)) and value:
            attrs[name] = make(list(value))
            swapped += 1
    for name, value in list(attrs.items()):
        if name in targets:
            continue
        for child in (value if isinstance(value, (list, tuple)) else (value,)):
            if isinstance(child, (list, tuple)):
                for grandchild in child:
                    swapped += _one_shot(grandchild, make, seen)
            elif isinstance(child, dict):
                for grandchild in child.values():
                    swapped += _one_shot(grandchild, make, seen)
            else:
                swapped += _one_shot(child, make, seen)
    return swapped


def _check_one_shot(query, dialect, kind, mode="shadow"):
    opts = diff.DIALECTS[dialect]
    try:
        expected = diff._render(peewee.Context, query, opts)
    except Exception:  # noqa: BLE001 - peewee refuses the generated query
        assume(False)
    swapped = _one_shot(query, _ONE_SHOT[kind])
    event(f"one-shot inputs: {min(swapped, 3)}{'+' if swapped > 3 else ''}")
    rufee.configure(mode=mode, fallback=True)
    rufee.stats.reset()
    got = diff._render(rufee.Context, query, opts)
    if mode == "rust":
        # One render: Rust consumes the one-shot input itself, as peewee would.
        assert rufee.stats.fallback == 0
    assert got[0] == expected[0]
    assert diff._typed(got[1]) == diff._typed(expected[1])
    assert rufee.stats.mismatch == 0
    assert rufee.stats.errors == 0


_kinds = st.sampled_from(sorted(_ONE_SHOT))
_modes = st.sampled_from(["rust", "shadow"])


@diff.SETTINGS
@given(query=diff.select_query(), dialect=diff.dialects, kind=_kinds, mode=_modes)
def test_one_shot_select(query, dialect, kind, mode):
    _check_one_shot(query, dialect, kind, mode)


@diff.SETTINGS
@given(query=diff.source_subquery_select(), dialect=diff.dialects, kind=_kinds, mode=_modes)
def test_one_shot_sources(query, dialect, kind, mode):
    _check_one_shot(query, dialect, kind, mode)


@diff.SETTINGS
@given(query=diff.insert_query(), dialect=diff.dialects, kind=_kinds, mode=_modes)
def test_one_shot_insert(query, dialect, kind, mode):
    _check_one_shot(query, dialect, kind, mode)


@diff.SETTINGS
@given(query=diff.update_query(), dialect=diff.dialects, kind=_kinds, mode=_modes)
def test_one_shot_update(query, dialect, kind, mode):
    _check_one_shot(query, dialect, kind, mode)
