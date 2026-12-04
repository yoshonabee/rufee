"""Executed Model API calls must behave exactly as with plain peewee.

The render-level tests compare SQL strings. This module goes one step further
for the call shapes applications actually use (``get``, ``get_or_create``,
``save``, ``bulk_update``, model instances as values, lazy foreign keys,
``prefetch``, callable defaults combined with one-shot rows): every case runs
on a fresh sqlite database once with ``mode="off"`` and once in the mode under
test, and the executed statements (SQL and typed parameters), the outcome and
the final table contents must be identical.
"""

from __future__ import annotations

import enum
import itertools
import json
import re
import threading

import peewee
import pytest
import rufee
from peewee import Case, fn

MODES = ["rust", "shadow"]

_ADDRESS = re.compile(r" at 0x[0-9a-f]+")


class Status(enum.IntEnum):
    NEW = 1
    DONE = 2


class JSONTextField(peewee.TextField):
    def db_value(self, value):
        if value is None or isinstance(value, peewee.Node):
            return value
        return json.dumps(value)

    def python_value(self, value):
        return value if value is None else json.loads(value)


def _models(db):
    """Fresh model classes bound to ``db``; callable defaults count per database."""
    counter = itertools.count(1)

    def next_id():
        return f"ev-{next(counter)}"

    class Base(peewee.Model):
        class Meta:
            database = db

    class Item(Base):
        code = peewee.CharField(unique=True)
        name = peewee.CharField()
        qty = peewee.IntegerField(default=0)
        data = JSONTextField(null=True)
        status = peewee.Field(null=True)  # no conversion: the parameter is the caller's object

        class Meta:
            table_name = "item"

    class Cart(Base):
        # A foreign key to a non-primary-key column, stored under its own column name.
        item = peewee.ForeignKeyField(Item, field=Item.code, column_name="item_code", backref="carts")
        uid = peewee.CharField()

        class Meta:
            table_name = "cart"

    class Event(Base):
        id = peewee.CharField(primary_key=True, default=next_id)
        name = peewee.CharField(unique=True)
        note = peewee.CharField(default="")

        class Meta:
            table_name = "event"

    return {"Item": Item, "Cart": Cart, "Event": Event}


def _seed(m):
    m["Item"].insert_many([
        {"code": "c1", "name": "n1", "qty": 1, "data": [1], "status": 1},
        {"code": "c2", "name": "n2", "qty": 2, "data": {"k": 2}, "status": 2},
        {"code": "c3", "name": "n3", "qty": 3, "data": None, "status": 1},
    ]).execute()
    m["Cart"].insert_many([
        {"item": "c1", "uid": "u1"}, {"item": "c2", "uid": "u1"}, {"item": "c2", "uid": "u2"}, {"item": "c3", "uid": "u3"},
    ]).execute()
    m["Event"].insert_many([{"id": "seed-1", "name": "s1"}]).execute()


def _param(p):
    if isinstance(p, str):
        return ("str", _ADDRESS.sub(" at 0x", p))
    if isinstance(p, (int, float, bytes, type(None))):
        return (type(p).__name__, p)
    return ("object", type(p).__name__)


def _plain(value):
    if isinstance(value, peewee.Model):
        return (type(value).__name__, {k: _plain(v) for k, v in sorted(value.__data__.items())})
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return ("object", type(value).__name__)


def _execute(op, mode):
    """Run ``OPS[op]`` on a fresh database in ``mode``; return everything observable."""
    db = peewee.SqliteDatabase(":memory:")
    db.context_class = rufee.Context
    m = _models(db)
    db.connect()
    db.create_tables(list(m.values()))
    rufee.configure(mode="off")
    _seed(m)

    executed = []
    original = db.execute_sql

    def recording(sql, params=None, *args, **kwargs):
        executed.append((sql, [_param(p) for p in (params or ())]))
        return original(sql, params, *args, **kwargs)

    db.execute_sql = recording
    rufee.configure(mode=mode)
    rufee.stats.reset()
    try:
        outcome = ("ok", _plain(OPS[op](m)))
    except Exception as exc:  # noqa: BLE001 - the exception type is part of the outcome
        outcome = ("raises", type(exc).__name__)
    finally:
        rufee.configure(mode="off")
        db.execute_sql = original
    stats = rufee.stats.snapshot()
    state = {name: [list(r) for r in M.select().order_by(M._meta.primary_key).tuples()] for name, M in m.items()}
    db.close()
    return {"outcome": outcome, "executed": executed, "state": state}, stats


def _gen(items):
    return (x for x in items)


def _save_update(m):
    item = m["Item"].get_by_id(1)
    item.qty = 7
    return item.save()


def _save_only(m):
    item = m["Item"].get_by_id(1)
    item.qty, item.name = 9, "changed-but-not-saved"
    return item.save(only=[m["Item"].qty])


def _save_dirty(m):
    item = m["Item"].get(m["Item"].code == "c2")
    item.data = ["x", "y"]
    return item.save(only=item.dirty_fields)


def _bulk_update(m, batch_size):
    items = list(m["Item"].select().order_by(m["Item"].id))
    items[0].data = ["x", "y"]
    items[1].qty = 5
    items[2].data = {"z": None}
    return m["Item"].bulk_update(items, fields=[m["Item"].data, m["Item"].qty], batch_size=batch_size)


OPS = {
    # --- terminals ------------------------------------------------------------
    "get": lambda m: m["Item"].get(m["Item"].code == "c2"),
    "get_kwargs": lambda m: m["Item"].get(code="c3", qty=3),
    "get_missing": lambda m: m["Item"].get(m["Item"].code == "zz"),
    "get_or_none_hit": lambda m: m["Item"].get_or_none(m["Item"].qty.in_(_gen([2]))),
    "get_or_none_miss": lambda m: m["Item"].get_or_none(m["Item"].code == "zz"),
    "get_by_id": lambda m: m["Item"].get_by_id(3),
    "getitem": lambda m: m["Item"][2],
    "first": lambda m: m["Item"].select().where(m["Item"].qty > 1).order_by(m["Item"].qty.desc()).first(),
    "scalar": lambda m: m["Item"].select(fn.SUM(m["Item"].qty)).where(m["Item"].code.in_(_gen(["c1", "c3"]))).scalar(),
    "count": lambda m: m["Item"].select().where(m["Item"].qty >= 2).count(),
    "count_distinct": lambda m: m["Cart"].select(m["Cart"].uid).distinct().count(),
    "count_limit": lambda m: m["Item"].select().order_by(m["Item"].id).limit(2).count(),
    "exists": lambda m: m["Item"].select().where(m["Item"].code == "c1").exists(),
    "paginate_dicts": lambda m: list(m["Item"].select().order_by(m["Item"].id).paginate(2, 1).dicts()),
    "iterator": lambda m: [i.code for i in m["Item"].select().order_by(m["Item"].id).iterator()],
    "tuples": lambda m: list(m["Item"].select(m["Item"].code, m["Item"].data).order_by(m["Item"].id).tuples()),
    "namedtuples": lambda m: [tuple(r) for r in m["Item"].select(m["Item"].code).order_by(m["Item"].id).namedtuples()],
    "save_insert": lambda m: m["Item"](code="c9", name="n9", data={"a": [1]}).save(),
    "save_update": _save_update,
    "save_only": _save_only,
    "save_only_dirty": _save_dirty,
    "delete_instance": lambda m: m["Event"].get_by_id("seed-1").delete_instance(),
    "delete_by_id": lambda m: m["Item"].delete_by_id(3),
    "replace": lambda m: m["Event"].replace(id="seed-1", name="s1-replaced").execute(),
    "on_conflict_ignore": lambda m: m["Event"].insert(id="seed-1", name="s1").on_conflict_ignore().execute(),
    "get_or_create_existing": lambda m: m["Item"].get_or_create(code="c1", defaults={"name": "x"}),
    "get_or_create_new": lambda m: m["Item"].get_or_create(code="c8", defaults={"name": "n8"}),
    # A one-shot value compared with `=` is not expanded by peewee: the
    # generator object itself is the parameter. Whatever plain peewee does
    # with it (here the driver rejects it), rufee must do the same, including
    # in the create() retry that renders it again.
    "get_or_create_generator": lambda m: m["Item"].get_or_create(code=_gen(["c1"]), defaults={"name": "x"}),
    "bulk_update": lambda m: _bulk_update(m, None),
    "bulk_update_batch_1": lambda m: _bulk_update(m, 1),
    # --- model instances as values -------------------------------------------
    "fk_eq_instance": lambda m: [c.id for c in m["Cart"].select().where(m["Cart"].item == m["Item"].get_by_id(2))],
    "fk_in_list": lambda m: [c.id for c in m["Cart"].select().where(
        m["Cart"].item.in_(list(m["Item"].select().where(m["Item"].id.in_([1, 3]))))).order_by(m["Cart"].id)],
    "fk_in_tuple": lambda m: [c.id for c in m["Cart"].select().where(
        m["Cart"].item.in_(tuple(m["Item"].select().where(m["Item"].id.in_([1, 3]))))).order_by(m["Cart"].id)],
    "fk_in_generator": lambda m: [c.id for c in m["Cart"].select().where(
        m["Cart"].item.in_(i for i in m["Item"].select().where(m["Item"].id.in_([2, 3])))).order_by(m["Cart"].id)],
    "plain_column_eq_instance": lambda m: m["Cart"].select().where(m["Cart"].uid == m["Item"].get_by_id(1)).count(),
    "update_fk_instance": lambda m: m["Cart"].update(item=m["Item"].get_by_id(3)).where(m["Cart"].uid == "u2").execute(),
    "create_fk_instance": lambda m: m["Cart"].create(item=m["Item"].get_by_id(1), uid="u9").id,
    "insert_fk_instance": lambda m: m["Cart"].insert(item=m["Item"].get_by_id(2), uid="u8").execute(),
    "lazy_fk_access": lambda m: [(c.id, c.item.name) for c in m["Cart"].select().order_by(m["Cart"].id)],
    "join_select_related": lambda m: [(c.id, c.item.name) for c in m["Cart"].select(m["Cart"], m["Item"])
                                      .join(m["Item"]).where(m["Item"].code.in_(_gen(["c1", "c2"]))).order_by(m["Cart"].id)],
    "prefetch": lambda m: [(i.code, sorted(c.uid for c in i.carts)) for i in peewee.prefetch(
        m["Item"].select().order_by(Case(m["Item"].code, _gen([("c3", 0), ("c1", 1)]), 9)),
        m["Cart"].select().where(m["Cart"].uid.in_(_gen(["u1", "u2", "u3"]))))],
    # --- callable defaults with one-shot rows --------------------------------
    "default_insert_many_generator": lambda m: m["Event"].insert_many({"name": n} for n in "abc").execute(),
    "default_insert_many_map": lambda m: m["Event"].insert_many(map(lambda n: {"name": n}, "abc")).execute(),
    "default_insert_many_iter": lambda m: m["Event"].insert_many(iter([{"name": "a"}, {"name": "b"}])).execute(),
    "default_insert_many_zip_fields": lambda m: m["Event"].insert_many(
        zip("ab", "xy"), fields=[m["Event"].name, m["Event"].note]).execute(),
    "default_insert_many_on_conflict": lambda m: m["Event"].insert_many(_gen([{"name": "s1"}, {"name": "b"}]))
    .on_conflict(conflict_target=[m["Event"].name], preserve=[m["Event"].note]).execute(),
    "default_bulk_create": lambda m: m["Event"].bulk_create([m["Event"](name=n) for n in "ab"]),
    "default_create": lambda m: m["Event"].create(name="c").id,
    # --- enum members as values ----------------------------------------------
    "enum_operand_unconverted": lambda m: [i.code for i in m["Item"].select().where(m["Item"].status == Status.DONE)],
    "enum_in_unconverted": lambda m: [i.code for i in m["Item"].select().where(
        m["Item"].status.in_([Status.NEW, Status.DONE])).order_by(m["Item"].id)],
    "enum_converted_int": lambda m: m["Item"].update(qty=Status.DONE).where(m["Item"].qty.in_(_gen([Status.NEW]))).execute(),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", sorted(OPS))
def test_model_api_like_peewee(op, mode):
    expected, _ = _execute(op, "off")
    got, stats = _execute(op, mode)
    assert got == expected
    assert stats["errors"] == 0
    assert stats["mismatch"] == 0


def test_cases_reach_the_database():
    # Guard against a vacuous comparison: every case runs at least one statement.
    for op in OPS:
        observed, _ = _execute(op, "off")
        assert observed["executed"], op


@pytest.mark.parametrize("mode", MODES)
def test_callable_default_that_runs_a_query(mode, tmp_path):
    # The process-wide lock that guards shadow-mode stand-ins must let a
    # callable default render a query of its own, with one-shot input, while
    # the outer render (also with one-shot rows) holds it; a non-reentrant
    # lock would hang. The insert runs in a worker thread so a hang fails the
    # test instead of the run, on a file database that thread can see. The
    # rows must get the ids the default computed, once per row, as with plain
    # peewee.
    results = {}
    for run_mode in ("off", mode):
        db = peewee.SqliteDatabase(str(tmp_path / f"nested-{run_mode}.db"))
        db.context_class = rufee.Context
        m = _models(db)
        db.connect()
        db.create_tables(list(m.values()))
        rufee.configure(mode="off")
        _seed(m)
        Item = m["Item"]
        counter = itertools.count(1)

        def next_id(Item=Item, counter=counter):
            hits = Item.select().where(Item.code.in_(_gen(["c1", "c2"]))).order_by(
                Case(Item.code, _gen([("c1", 0)]), 1)).count()
            return f"q-{hits}-{next(counter)}"

        class Logged(peewee.Model):
            id = peewee.CharField(primary_key=True, default=next_id)
            name = peewee.CharField()

            class Meta:
                database = db
                table_name = "logged"

        db.create_tables([Logged])
        rufee.configure(mode=run_mode)
        rufee.stats.reset()
        def insert(Logged=Logged):
            Logged.insert_many({"name": n} for n in "xyz").execute()

        worker = threading.Thread(target=insert, daemon=True)
        worker.start()
        worker.join(timeout=30)
        assert not worker.is_alive(), "render deadlocked"
        rufee.configure(mode="off")
        results[run_mode] = sorted(Logged.select(Logged.id, Logged.name).tuples())
        assert rufee.stats.errors == 0 and rufee.stats.mismatch == 0
    assert results[mode] == results["off"]
    assert [r[0] for r in results["off"]] == ["q-2-1", "q-2-2", "q-2-3"]

