"""Shortcuts the renderer takes must not change its output.

Each shortcut skips a Python call peewee makes (``Field.__hash__`` per insert
row lookup, ``db_value`` / ``adapt`` per insert cell, the ``Metadata.table``
property, a second render of an ``IN`` operand) where the call's result is
known. These tests aim at the edges of each one: the cases where the result
is *not* known and the call must still be made. peewee's render is the oracle;
parameters are compared with their types, since ``True == 1`` and
``1 == 1.0`` would hide a skipped conversion.
"""

import datetime
import decimal
import enum

import peewee
import pytest
from peewee import SQL, Value

import rufee
from rufee import _native

SQLITE = peewee.SqliteDatabase(":memory:").get_context_options()


def both(query, opts=SQLITE):
    """Render strictly with rufee, compare with peewee, return rufee's output."""
    rufee.configure(fallback=False)
    rufee.stats.reset()
    expected = peewee.Context(**opts).sql(query).query()
    got = rufee.Context(**opts).sql(query).query()
    assert rufee.stats.rust == 1, "query did not go through the Rust renderer"
    assert got[0] == expected[0]
    assert [(type(v), v) for v in got[1]] == [(type(v), v) for v in expected[1]]
    return got


def make_models():
    """Fresh models per test: some tests patch fields."""
    db = peewee.SqliteDatabase(":memory:")

    class Base(peewee.Model):
        class Meta:
            database = db

    class Shop(Base):
        sid = peewee.CharField(primary_key=True)

    class Owner(Base):
        name = peewee.CharField()

    class Item(Base):
        name = peewee.CharField(null=True)
        qty = peewee.IntegerField(null=True)
        ratio = peewee.FloatField(null=True)
        active = peewee.BooleanField(null=True)
        created = peewee.DateTimeField(null=True)
        price = peewee.DecimalField(null=True)
        shop = peewee.ForeignKeyField(Shop, null=True)
        owner = peewee.ForeignKeyField(Owner, null=True)
        blob = peewee.Field(null=True)

    return Shop, Owner, Item


class Color(enum.IntEnum):
    RED = 1


class Tag(str):
    pass


# One column per test; each value is one that a plan answers itself, or one
# that must still go through the field's db_value (converted to another type
# or object). Two rows or more, so the plans are used at all.
VALUES = {
    "name": ["x", "", None, b"bytes", 5, 1.5, Tag("sub"), True],
    "qty": [1, 0, None, True, False, "7", 2.9, Color.RED],
    "ratio": [1.5, None, 2, "3.5", True],
    "active": [True, False, None, 1, 0, "", "x"],
    "created": [datetime.datetime(2020, 1, 2, 3, 4, 5), None, "2020-01-02 03:04:05",
                datetime.date(2020, 1, 2), ""],
    "price": [decimal.Decimal("1.50"), 2, None, 0, "3.25"],
    "shop": ["abc", None, 5, Tag("t")],
    "owner": [3, None, True, "4"],
    "blob": [object, None, [1, 2]],
}


@pytest.mark.parametrize("column", sorted(VALUES))
def test_insert_many_converts_like_peewee(column):
    Shop, Owner, Item = make_models()
    rows = [{column: v} for v in VALUES[column]]
    both(Item.insert_many(rows))


def test_insert_many_model_instances_as_foreign_keys():
    Shop, Owner, Item = make_models()
    shop, owner = Shop(sid="s1"), Owner(id=9, name="o")
    both(Item.insert_many([{"shop": shop, "owner": owner}, {"shop": "s2", "owner": 2}]))


def test_insert_many_subclass_overriding_db_value():
    db = peewee.SqliteDatabase(":memory:")

    class Upper(peewee.CharField):
        def db_value(self, value):
            return None if value is None else value.upper()

    class Lower(peewee.CharField):
        def adapt(self, value):
            return value.lower()

    class Thing(peewee.Model):
        up = Upper()
        low = Lower()

        class Meta:
            database = db

    _, params = both(Thing.insert_many([{"up": "a", "low": "B"}, {"up": "c", "low": "D"}]))
    assert params == ["A", "b", "C", "d"]


def test_insert_many_instance_override_of_db_value_and_adapt():
    Shop, Owner, Item = make_models()
    Item.name.db_value = lambda value: "patched"
    Item.qty.adapt = lambda value: -1
    _, params = both(Item.insert_many([{"name": "a", "qty": 1}, {"name": "b", "qty": 2}]))
    assert "patched" in params and -1 in params


def test_insert_many_class_patched_after_a_render(monkeypatch):
    Shop, Owner, Item = make_models()
    query = Item.insert_many([{"name": "a"}, {"name": "b"}])
    both(query)
    monkeypatch.setattr(peewee._StringField, "adapt", lambda self, value: "patched")
    _, params = both(Item.insert_many([{"name": "a"}, {"name": "b"}]))
    assert params == ["patched", "patched"]


def test_insert_many_foreign_key_to_overridden_primary_key():
    db = peewee.SqliteDatabase(":memory:")

    class Code(peewee.CharField):
        def db_value(self, value):
            return None if value is None else "code:" + value

    class Parent(peewee.Model):
        code = Code(primary_key=True)

        class Meta:
            database = db

    class Child(peewee.Model):
        parent = peewee.ForeignKeyField(Parent)

        class Meta:
            database = db

    _, params = both(Child.insert_many([{"parent": "a"}, {"parent": "b"}]))
    assert params == ["code:a", "code:b"]


def test_insert_single_row_and_tuple_rows():
    Shop, Owner, Item = make_models()
    both(Item.insert(name="a", qty=1))
    both(Item.insert_many([("a", 1), ("b", 2)], fields=[Item.name, Item.qty]))


# --------------------------------------------------------------------------- row lookups


def test_insert_rows_keyed_by_fields_names_and_column_names():
    db = peewee.SqliteDatabase(":memory:")

    class Thing(peewee.Model):
        label = peewee.CharField(column_name="label_col")
        qty = peewee.IntegerField(default=0)

        class Meta:
            database = db

    rows = [
        {"label": "by name"},
        {"label_col": "by column name", "qty": 2},
        {Thing.label: "by field"},
        {Thing.label: "field wins", "label": "name loses"},
    ]
    both(Thing.insert_many(rows))


def test_insert_rows_dict_subclass_and_mapping():
    import collections

    Shop, Owner, Item = make_models()
    rows = [collections.OrderedDict(name="a", qty=1), collections.UserDict(name="b", qty=2)]
    both(Item.insert_many(rows))


def test_insert_row_key_whose_hash_collides_with_a_field():
    """A str key with the field's hash is compared with ``Field.__eq__``.

    That returns an Expression, which is truthy, so peewee reads the value
    under the colliding key for the field. The hash shortcut must not skip it.
    """
    db = peewee.SqliteDatabase(":memory:")

    class Clashing(peewee.CharField):
        def __hash__(self):
            return hash("other")

    class Thing(peewee.Model):
        code = Clashing(null=True)

        class Meta:
            database = db

    rows = [{"other": "A"}, {"other": "B", "code": "C"}, {"code": "D"}]
    _, params = both(Thing.insert_many(rows, fields=[Thing.code]))
    assert params == ["A", "B", "D"]


def test_insert_row_with_unhashable_column_raises_like_peewee():
    db = peewee.SqliteDatabase(":memory:")

    class Unhashable(peewee.CharField):
        __hash__ = None

    class Thing(peewee.Model):
        code = Unhashable(null=True)

        class Meta:
            database = db

    rufee.configure(fallback=False)
    rows = [{"code": "a"}, {"code": "b"}]
    with pytest.raises(TypeError):
        peewee.Context(**SQLITE).sql(Thing.insert_many(rows)).query()
    with pytest.raises(TypeError):
        rufee.Context(**SQLITE).sql(Thing.insert_many(rows)).query()


# --------------------------------------------------------------------------- IN operands


class Counting(peewee.IntegerField):
    calls = 0

    def db_value(self, value):
        Counting.calls += 1
        return super().db_value(value)


def counted_model():
    db = peewee.SqliteDatabase(":memory:")

    class Row(peewee.Model):
        n = Counting()

        class Meta:
            database = db

    return Row


IN_OPERANDS = {
    "empty-list": [],
    "empty-tuple": (),
    "empty-set": set(),
    "empty-range": range(0),
    "list": [1, 2],
    "list-with-node": [1, SQL("2")],
    "list-of-empty-sql": [SQL("")],
    "tuple-of-empty-sql": (SQL(""),),
    "empty-value": Value([]),
    "value": Value([1, 2]),
    "value-of-empty-sql": Value([SQL("")]),
    "scalar-value": Value(5),
}


@pytest.mark.parametrize("rhs", IN_OPERANDS.values(), ids=IN_OPERANDS.keys())
@pytest.mark.parametrize("op", ["in_", "not_in"])
def test_in_operand_emptiness_like_peewee(rhs, op):
    Row = counted_model()
    both(Row.select().where(getattr(Row.n, op)(rhs)))


def test_in_operand_is_converted_once_like_peewee():
    """peewee decides a list or a Value without rendering it."""
    Row = counted_model()
    for rhs in ([1, SQL("2"), 3], Value([1, 2, SQL("3")])):
        Counting.calls = 0
        peewee.Context(**SQLITE).sql(Row.select().where(Row.n.in_(rhs))).query()
        expected = Counting.calls
        Counting.calls = 0
        rufee.Context(**SQLITE).sql(Row.select().where(Row.n.in_(rhs))).query()
        assert Counting.calls == expected


def test_in_subquery_is_still_probed_like_peewee():
    """A sub-select is rendered once to see whether it is empty, as in peewee."""
    Row = counted_model()
    query = Row.select().where(Row.n.in_(Row.select(Row.n).where(Row.n > 1)))
    Counting.calls = 0
    peewee.Context(**SQLITE).sql(query).query()
    expected = Counting.calls
    Counting.calls = 0
    rufee.Context(**SQLITE).sql(query).query()
    assert Counting.calls == expected == 2


# --------------------------------------------------------------------------- Metadata.table


def test_table_built_on_first_use():
    Shop, Owner, Item = make_models()
    del Item._meta.table  # the deleter resets `_table` to None
    assert Item._meta._table is None
    both(Item.select().where(Item.qty > 1))


def test_metadata_overriding_the_table_property():
    from playhouse.shortcuts import ThreadSafeDatabaseMetadata

    db = peewee.SqliteDatabase(":memory:")

    class Thing(peewee.Model):
        name = peewee.CharField()

        class Meta:
            database = db
            model_metadata_class = ThreadSafeDatabaseMetadata

    both(Thing.select().where(Thing.name == "a"))
    both(Thing.insert_many([{"name": "a"}, {"name": "b"}]))
    both(Thing.update(name="b").where(Thing.name == "a"))


def test_native_render_leaves_the_settings_untouched():
    Shop, Owner, Item = make_models()
    settings = dict(SQLITE)
    before = dict(settings)
    _native.render(Item.insert(name="a").on_conflict_ignore(), 1, False, settings)
    assert settings == before
