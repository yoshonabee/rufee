"""What a render leaves behind, and in which order it reads its input.

Rendering a query is not side-effect free when the query holds one-shot
input: peewee consumes it, in the order it walks the tree. rufee must leave the
query in the state plain peewee leaves it, and read shared input in the same
order, in ``rust`` and in ``shadow`` mode. Every check renders a fresh query
with plain peewee and with rufee, the same number of times, and compares each
render.
"""

import re
import threading

import peewee
import pytest
from peewee import SQL, Case, Value, fn

import rufee

MODES = ["rust", "shadow"]

_ADDRESS = re.compile(r" at 0x[0-9a-f]+")


def _normalize(params):
    out = []
    for p in params:
        if isinstance(p, str):
            p = _ADDRESS.sub(" at 0x", p)
        elif not isinstance(p, (int, float, bool, bytes, type(None))):
            p = ("object", type(p).__name__)
        out.append(p)
    return out


def _outcome(ctx_factory, query):
    try:
        sql, params = ctx_factory().sql(query).query()
    except Exception as exc:  # noqa: BLE001 - the exception type is the outcome
        return ("raises", type(exc))
    return (sql, _normalize(params))


def _renders(db, build, mode, times):
    """Render one fresh query ``times`` times in ``mode``; return each outcome."""
    rufee.configure(mode=mode)
    rufee.stats.reset()
    query = build()
    return [_outcome(db.get_sql_context, query) for _ in range(times)]


def _assert_like_peewee(db, build, mode, times=2):
    expected = _renders(db, build, "off", times)
    got = _renders(db, build, mode, times)
    assert got == expected
    assert rufee.stats.errors == 0
    assert rufee.stats.mismatch == 0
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


# --- rendering twice --------------------------------------------------------
#
# The second render of a query holding one-shot input sees what the first one
# left. With plain peewee that is usually an empty CASE or a missing row;
# rufee must produce the same second render, not a "better" one.

TWICE = {
    "case_branches": lambda R: R.select(Case(R.name, _gen([("a", 1), ("b", 2)]), 0).alias("x")),
    "case_branches_map": lambda R: R.select(
        Case(R.name, map(tuple, [("a", 1), ("b", 2)]), 0).alias("x")),
    "case_then_generator": lambda R: R.select(Case(R.name, [("a", _gen([1, 2]))], 0).alias("x")),
    "function_argument": lambda R: R.select(fn.COALESCE(R.qty, _gen([1, 2])).alias("x")),
    "comparison_operand": lambda R: R.select(R.id).where(R.qty == _gen([1, 2])),
    "limit": lambda R: R.select(R.id).limit(_gen([3])),
    "sql_params": lambda R: R.select(R.id).where(SQL("qty IN (?, ?)", _gen([1, 2]))),
    "values_list_rows": lambda R: peewee.Select(
        [peewee.ValuesList(_gen([(1,), (2,)]), columns=("v",), alias="vl")],
        [SQL("*")]).bind(R._meta.database),
    "insert_rows": lambda R: R.insert_many(_gen([("a", 1), ("b", 2)]), fields=[R.name, R.qty]),
    "insert_rows_dicts": lambda R: R.insert_many(_gen([{"name": "a"}, {"name": "b"}])),
    "insert_fields": lambda R: R.insert_many([("a", 1)], fields=_gen([R.name, R.qty])),
    "update_case": lambda R: R.update(qty=R.qty + Case(R.name, _gen([("a", 1)]), 0)),
    "in_generator": lambda R: R.select(R.id).where(R.name.in_(_gen(["a", "b"]))),
    "in_map": lambda R: R.select(R.id).where(R.name.in_(map(str, ["a", "b"]))),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(TWICE))
def test_render_twice_like_peewee(db, Row, mode, name):
    _assert_like_peewee(db, lambda: TWICE[name](Row), mode, times=3)


# --- one iterator, two positions -------------------------------------------
#
# The same generator object in two places of one query: peewee consumes it in
# the first place it renders. rufee must give the items to the same place.


def _shared(R, where_a, where_b):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        a = Case(R.name, g, 0)
        b = Case(R.name, g, 0)
        q = R.select(**{}).select(*([a.alias("a")] if where_a == "select" else []),
                                  *([b.alias("b")] if where_b == "select" else []),
                                  R.id)
        if where_a == "where":
            q = q.where(a == 1)
        if where_b == "where":
            q = q.where(b == 1)
        if where_a == "order_by":
            q = q.order_by(a)
        if where_b == "order_by":
            q = q.order_by_extend(b)
        if where_b == "group_by":
            q = q.group_by(b)
        if where_b == "having":
            q = q.group_by(R.id).having(b > 0)
        return q
    return build


SHARED = [
    ("select", "select"),
    ("select", "where"),
    ("select", "order_by"),
    ("where", "order_by"),
    ("where", "group_by"),
    ("select", "having"),
    ("order_by", "order_by"),
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("where_a, where_b", SHARED, ids=[f"{a}-{b}" for a, b in SHARED])
def test_shared_iterator_goes_where_peewee_puts_it(db, Row, mode, where_a, where_b):
    _assert_like_peewee(db, _shared(Row, where_a, where_b), mode)


@pytest.mark.parametrize("mode", MODES)
def test_shared_iterator_in_subquery_and_outer_query(db, Row, mode):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        inner = Row.select(Row.id).where(Case(Row.name, g, 0) == 1)
        return Row.select(Case(Row.name, g, 0).alias("x")).where(Row.id.in_(inner))
    _assert_like_peewee(db, build, mode)


@pytest.mark.parametrize("mode", MODES)
def test_shared_iterator_in_cte_and_body(db, Row, mode):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        cte = Row.select(Row.id, Case(Row.name, g, 0).alias("k")).cte("c")
        return (Row.select(Case(Row.name, g, 0).alias("x"))
                .join(cte, on=(Row.id == cte.c.id)).with_cte(cte))
    _assert_like_peewee(db, build, mode)


@pytest.mark.parametrize("mode", MODES)
def test_shared_iterator_in_compound_select(db, Row, mode):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        lhs = Row.select(Case(Row.name, g, 0).alias("x"))
        rhs = Row.select(Case(Row.name, g, 0).alias("x"))
        return lhs | rhs
    _assert_like_peewee(db, build, mode)


@pytest.mark.parametrize("mode", MODES)
def test_shared_iterator_in_update_set_and_where(db, Row, mode):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        return Row.update(qty=Case(Row.name, g, 0)).where(Case(Row.name, g, 0) > 0)
    _assert_like_peewee(db, build, mode)


@pytest.mark.parametrize("mode", MODES)
def test_shared_iterator_in_update_columns(db, Row, mode):
    # peewee renders SET in column sort order, not dict order.
    def build():
        g = _gen([("a", 1), ("b", 2)])
        return Row.update({Row.qty: Case(Row.name, g, 0), Row.name: Case(Row.name, g, "z")})
    _assert_like_peewee(db, build, mode)


@pytest.mark.parametrize("mode", MODES)
def test_shared_iterator_in_insert_rows_and_on_conflict(db, Row, mode):
    def build():
        g = _gen([("a", 1), ("b", 2)])
        return (Row.insert_many([("a", Case(SQL("'a'"), g, 0))], fields=[Row.name, Row.qty])
                .on_conflict(conflict_target=[Row.name],
                             update={Row.qty: Case(Row.name, g, 0)}))
    _assert_like_peewee(db, build, mode)


# --- the IN emptiness probe -------------------------------------------------
#
# Before rendering ``x IN rhs``, peewee renders ``rhs`` once on a scratch
# context to see whether it is ``()``. One-shot input inside ``rhs`` is
# consumed by that probe.

PROBE = {
    "sql_with_generator_params": lambda R: R.select(R.id).where(
        R.qty.in_(SQL("(?, ?)", _gen([1, 2])))),
    "function_with_generator_argument": lambda R: R.select(R.id).where(
        R.qty.in_(fn.JSON_ARRAY(_gen([1, 2])))),
    "subquery_with_case_generator": lambda R: R.select(R.id).where(
        R.qty.in_(R.select(Case(R.name, _gen([("a", 1)]), 0)))),
    "values_list_generator": lambda R: R.select(R.id).where(
        R.qty.in_(peewee.ValuesList(_gen([(1,), (2,)])))),
    "value_unpack_false": lambda R: R.select(R.id).where(
        R.qty.in_(Value(_gen([1, 2]), unpack=False))),
    "not_in_sql_generator": lambda R: R.select(R.id).where(
        R.qty.not_in(SQL("(?, ?)", _gen([1, 2])))),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", list(PROBE))
def test_in_probe_consumes_like_peewee(db, Row, mode, name):
    _assert_like_peewee(db, lambda: PROBE[name](Row), mode)


# --- clones share one-shot input --------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_count_then_select_shares_the_generator(db, Row, mode):
    db.connect()
    db.create_tables([Row])
    Row.insert_many([{"name": "a"}, {"name": "b"}]).execute()

    def run():
        q = Row.select(Row.name, Case(Row.name, _gen([("a", 1), ("b", 2)]), 0).alias("x"))
        try:
            n = q.count()
            rows = sorted((r.name, r.x) for r in q)
        except Exception as exc:  # noqa: BLE001
            return ("raises", type(exc))
        return (n, rows)

    rufee.configure(mode="off")
    expected = run()
    rufee.configure(mode=mode)
    rufee.stats.reset()
    assert run() == expected
    assert rufee.stats.mismatch == 0


@pytest.mark.parametrize("mode", MODES)
def test_clone_renders_after_original(db, Row, mode):
    def build():
        q = Row.select(Case(Row.name, _gen([("a", 1)]), 0).alias("x"))
        return q, q.where(Row.id > 0)

    rufee.configure(mode="off")
    q, c = build()
    expected = [_outcome(db.get_sql_context, q), _outcome(db.get_sql_context, c)]
    rufee.configure(mode=mode)
    rufee.stats.reset()
    q, c = build()
    assert [_outcome(db.get_sql_context, q), _outcome(db.get_sql_context, c)] == expected
    assert rufee.stats.mismatch == 0


# --- one query object, many threads ----------------------------------------


@pytest.fixture
def Event(db):
    lock = threading.Lock()
    calls = {"n": 0}

    def next_id():
        with lock:
            calls["n"] += 1
            return f"id-{calls['n']}"

    class Event(peewee.Model):
        id = peewee.CharField(primary_key=True, default=next_id)
        name = peewee.CharField()

        class Meta:
            database = db
            table_name = "event"

    Event.calls = calls
    return Event


@pytest.mark.parametrize("mode", MODES)
def test_one_insert_query_rendered_by_many_threads(db, Event, mode):
    # A query object kept at module level and executed from several threads.
    # Shadow mode installs per-render hooks on the query instance; concurrent
    # renders of the same instance must not see each other's hooks.
    rufee.configure(mode=mode)
    rufee.stats.reset()
    query = Event.insert(name="t")
    errors, results = [], []
    barrier = threading.Barrier(8)

    def render_many():
        barrier.wait()
        try:
            for _ in range(300):
                results.append(db.get_sql_context().sql(query).query())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=render_many) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert "get_default_data" not in query.__dict__
    # One default per render, as without rufee, and every render got its own.
    assert Event.calls["n"] == len(results) == 2400
    assert len({params[0] for _, params in results}) == 2400
    assert rufee.stats.mismatch == 0


@pytest.mark.parametrize("mode", MODES)
def test_one_select_query_rendered_by_many_threads(db, Row, mode):
    rufee.configure(mode=mode)
    rufee.stats.reset()
    query = Row.select().where((Row.name == "a") & Row.qty.in_([1, 2, 3])).order_by(Row.id)
    expected = _outcome(db.get_sql_context, query)
    errors, outcomes = [], []

    def render_many():
        try:
            for _ in range(300):
                outcomes.append(_outcome(db.get_sql_context, query))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=render_many) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert set(map(repr, outcomes)) == {repr(expected)}
    assert rufee.stats.mismatch == 0


@pytest.mark.parametrize("mode", ["off", *MODES])
def test_one_query_with_a_generator_rendered_by_many_threads(db, Row, mode):
    # Sharing a one-shot iterator between threads is a bug in the caller: one
    # render gets the items, the others see it consumed. rufee must keep that
    # outcome (one full CASE, the rest empty) and must not leave a stand-in
    # in the query.
    rufee.configure(mode=mode)
    rufee.stats.reset()
    branches = _gen([("a", 1), ("b", 2)])
    case = Case(Row.name, branches, 0)
    query = Row.select(case.alias("x"))
    outcomes = []
    barrier = threading.Barrier(8)

    def render():
        barrier.wait()
        for _ in range(50):
            outcomes.append(_outcome(db.get_sql_context, query))

    threads = [threading.Thread(target=render) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    full = [o for o in outcomes if "WHEN" in o[0]]
    assert len(full) == 1
    assert full[0][1] == ["a", 1, "b", 2, 0]
    assert case.expression_tuples is branches
    assert rufee.stats.errors == 0


# --- many threads, each with its own one-shot input --------------------------


class SubContext(rufee.Context):
    """An application-level subclass that only adds to __init__."""

    def __init__(self, **options):
        super().__init__(**options)


def _thread_queries(Row, thread_no, round_no, wrap):
    km = {f"k{thread_no}-{round_no}-{i}": thread_no * 1000 + round_no * 10 + i for i in range(1 + round_no % 4)}
    return [
        Row.update(qty=Row.qty + Case(Row.name, wrap(km.items()), 0)).where(Row.name.in_(wrap(km))),
        Row.select(Row.name, Case(None, wrap([(Row.name == k, v) for k, v in km.items()]), 0).alias("w"))
        .where(Row.name.in_(wrap(km)))
        .order_by(Case(Row.name, wrap(km.items())).desc()),
    ]


@pytest.mark.parametrize("mode", MODES)
def test_threads_render_their_own_one_shot_queries(db, Row, mode):
    # The usual shape in a threaded web server: every request builds fresh
    # queries holding generators, and they render at the same time through the
    # database's Context subclass. Shadow mode swaps stand-ins into each query
    # under one process-wide lock; no render may see another one's input.
    threads_n, rounds = 16, 40
    db.context_class = SubContext
    rufee.configure(mode="off")
    expected = {
        (t, r): [_outcome(db.get_sql_context, q) for q in _thread_queries(Row, t, r, list)]
        for t in range(threads_n)
        for r in range(rounds)
    }
    rufee.configure(mode=mode)
    rufee.stats.reset()
    got, errors = {}, []
    barrier = threading.Barrier(threads_n)

    def worker(t):
        barrier.wait()
        try:
            for r in range(rounds):
                got[(t, r)] = [_outcome(db.get_sql_context, q) for q in _thread_queries(Row, t, r, _gen)]
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(threads_n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert errors == []
    assert got == expected
    assert rufee.stats.errors == 0
    assert rufee.stats.mismatch == 0
    if mode == "shadow":
        assert rufee.stats.shadow == threads_n * rounds * 2
