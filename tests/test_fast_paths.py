"""Shortcuts the renderer takes must not change its output.

Each shortcut skips a Python call peewee makes (``Field.__hash__`` per insert
row lookup, ``db_value`` / ``adapt`` per insert cell or ``WHERE`` value, the
``Metadata.table`` property, ``isinstance`` on a plain value, a second render
of an ``IN`` operand) where the call's result is known. These tests aim at the edges of each one: the cases where the result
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


# --------------------------------------------------------------------------- WHERE / SET values


def same_outcome(build, opts=SQLITE):
    """``both``, for input peewee may refuse: then rufee must refuse it alike."""
    try:
        peewee.Context(**opts).sql(build()).query()
    except Exception as exc:  # noqa: BLE001 - the exception type is the outcome
        rufee.configure(fallback=False)
        with pytest.raises(type(exc)):
            rufee.Context(**opts).sql(build()).query()
        return None
    return both(build(), opts)


@pytest.mark.parametrize("column", sorted(VALUES))
def test_expression_values_convert_like_peewee(column):
    """A value compared with a field goes through that field's db_value."""
    Shop, Owner, Item = make_models()
    field = getattr(Item, column)
    for value in VALUES[column]:
        same_outcome(lambda: Item.select().where(field == value))
        same_outcome(lambda: Item.select().where(field.in_([value, value])))
        same_outcome(lambda: Item.select().where(field.between(value, value)))
        same_outcome(lambda: Item.update({field: value}).where(field != value))
        same_outcome(lambda: Item.delete().where(~(field == value)))


def test_expression_values_of_every_plain_type():
    """Plain values with no field to convert them, in each position."""
    Shop, Owner, Item = make_models()
    plain = ["s", "", 0, 1, -5, 2**70, 1.5, True, False, None, b"b", Tag("t"), Color.RED,
             decimal.Decimal("1.5"), datetime.date(2020, 1, 2), (1, "a"), [True, None],
             {1}, frozenset([2]), range(3), {"k": 1}]
    for value in plain:
        same_outcome(lambda: Item.select(Value(value), peewee.fn.COALESCE(value, 1)))
        same_outcome(lambda: Item.select().where(SQL("x") == value))
        same_outcome(lambda: Item.select().where(peewee.fn.F(Item.qty, value) == value))
        same_outcome(lambda: Item.select().where(SQL("? = 1", [value])))
        same_outcome(lambda: Item.select().limit(value))


def test_expression_subclass_overriding_db_value():
    db = peewee.SqliteDatabase(":memory:")

    class Upper(peewee.CharField):
        def db_value(self, value):
            return None if value is None else value.upper()

    class Wrapped(peewee.IntegerField):
        def adapt(self, value):
            return int(value) + 1000

    class Thing(peewee.Model):
        code = Upper(null=True)
        n = Wrapped(null=True)

        class Meta:
            database = db

    both(Thing.select().where((Thing.code == "ab") & Thing.code.in_(["cd", None, "ef"])))
    both(Thing.select().where((Thing.n == 1) | Thing.n.in_([2, 3]) | Thing.n.is_null()))
    both(Thing.update(code="x", n=5).where(Thing.code != "y"))


def test_expression_instance_override_of_db_value_and_adapt():
    Shop, Owner, Item = make_models()
    Item.name.db_value = lambda value: "db:%s" % value
    Item.qty.adapt = lambda value: value * 2
    both(Item.select().where((Item.name == "a") & Item.name.in_(["b", "c"])))
    both(Item.select().where((Item.qty == 1) & Item.qty.in_([2, 3])))
    both(Item.update(name="n", qty=4).where(Item.qty > 5))


def test_expression_class_patched_after_a_render(monkeypatch):
    Shop, Owner, Item = make_models()
    query = Item.select().where((Item.name == "a") & Item.qty.in_([1, 2]))
    before = both(query)
    monkeypatch.setattr(peewee.CharField, "db_value", lambda self, v: "patched:%s" % v, raising=False)
    monkeypatch.setattr(peewee.IntegerField, "adapt", lambda self, v: v + 100)
    after = both(query)
    assert after[1] == ["patched:a", 101, 102] != before[1]


def test_expression_foreign_key_values():
    Shop, Owner, Item = make_models()
    shop, owner = Shop(sid="s1"), Owner(id=9, name="o")
    both(Item.select().where((Item.shop == shop) & (Item.owner == owner)))
    both(Item.select().where(Item.shop.in_([shop, "s2", None]) & Item.owner.in_([owner, 3, "4", True])))
    both(Item.select().where((Item.shop == "s3") | (Item.owner == 5) | (Item.owner == Tag("6"))))
    both(Item.update(shop=shop, owner=7).where(Item.owner == owner))


class ReadCounting(peewee.IntegerField):
    """``db_value`` as a property: reading it is observable."""

    reads = 0

    @property
    def db_value(self):
        ReadCounting.reads += 1
        return lambda value: value


def test_expression_reads_a_custom_db_value_as_often_as_peewee():
    """peewee reads ``field.db_value`` once per expression, converted value or not."""
    db = peewee.SqliteDatabase(":memory:")

    class Row(peewee.Model):
        n = ReadCounting()
        m = peewee.IntegerField()

        class Meta:
            database = db

    for query in (
        Row.select().where(Row.n == Row.m),
        Row.select().where(Row.n.in_([1, 2, 3])),
        Row.select().where((Row.n == 1) & (Row.n > Row.m) & Row.n.is_null()),
    ):
        ReadCounting.reads = 0
        expected = peewee.Context(**SQLITE).sql(query).query()
        reads = ReadCounting.reads
        ReadCounting.reads = 0
        assert rufee.Context(**SQLITE).sql(query).query() == expected
        assert ReadCounting.reads == reads > 0


def test_expression_values_are_converted_as_often_as_peewee():
    Row = counted_model()
    for query in (
        Row.select().where(Row.n == 1),
        Row.select().where(Row.n.in_([1, 2, 3]) & (Row.n != 4)),
        Row.update(n=5).where(Row.n.between(1, 2)),
        Row.delete().where(Row.n.in_((1, 2))),
    ):
        Counting.calls = 0
        expected = peewee.Context(**SQLITE).sql(query).query()
        calls = Counting.calls
        Counting.calls = 0
        assert rufee.Context(**SQLITE).sql(query).query() == expected
        assert Counting.calls == calls > 0


def test_converter_rendering_another_query():
    """A db_value that renders a query of its own, in the middle of a render."""
    db = peewee.SqliteDatabase(":memory:")
    inner = []

    class Nested(peewee.CharField):
        def db_value(self, value):
            q = Other.select().where(Other.name.in_(v for v in (value, "z")))
            inner.append(rufee.Context(**SQLITE).sql(q).query())
            return value

    class Other(peewee.Model):
        name = peewee.CharField()

        class Meta:
            database = db

    class Thing(peewee.Model):
        code = Nested()

        class Meta:
            database = db

    rufee.configure(fallback=False)
    query = Thing.select().where(Thing.code.in_(["a", "b"]) & (Thing.code == "c"))
    assert rufee.Context(**SQLITE).sql(query).query() == peewee.Context(**SQLITE).sql(query).query()
    assert inner[:3] == inner[3:] and len(inner) == 6


# --------------------------------------------------------------------------- aliases


def test_table_referenced_many_times_with_and_without_alias():
    plain = peewee.Table("t")
    named = peewee.Table("t").alias("x")
    schema = peewee.Table("t", schema="main").alias("y")
    for t in (plain, named, schema):
        both(t.select(t.c.a, t.c.b, t.c.a).where((t.c.a == 1) & (t.c.b.in_([2, 3]))).order_by(t.c.a))
        both(t.update({t.c.a: t.c.b + 1}).where(t.c.a == 1))
        both(t.delete().where(t.c.a.in_(t.select(t.c.b).where(t.c.b > 1))))
        both(t.insert({t.c.a: 1, t.c.b: 2}))


def test_equal_tables_share_an_alias_and_distinct_ones_do_not():
    one, same, other = peewee.Table("t"), peewee.Table("t"), peewee.Table("u")
    both(one.select(one.c.a, same.c.b, other.c.c).join(other, on=(same.c.id == other.c.id)))
    x1, x2 = peewee.Table("t", alias="x"), peewee.Table("t", alias="x")
    both(x1.select(x1.c.a, x2.c.b).where(x2.c.a == 1))
    a, b = one.alias("a"), one.alias("b")
    both(a.select(a.c.id, b.c.id, one.c.id).join(b, on=(a.c.id == b.c.id)).join(one, on=(one.c.id == a.c.id)))


def test_model_with_table_alias_in_every_query_type():
    db = peewee.SqliteDatabase(":memory:")

    class Thing(peewee.Model):
        name = peewee.CharField()
        n = peewee.IntegerField(default=0)

        class Meta:
            database = db
            table_alias = "th"

    both(Thing.select().where(Thing.name == "a").order_by(Thing.n))
    both(Thing.update(n=Thing.n + 1).where(Thing.name == "a"))
    both(Thing.delete().where(Thing.n.in_(Thing.select(Thing.n).where(Thing.name == "b"))))
    both(Thing.insert(name="a"))
    both(Thing.insert_many([{"name": "a"}, {"name": "b", "n": 2}]))


def test_tables_across_alias_scopes():
    Shop, Owner, Item = make_models()
    Other = Item.alias()
    sub = Item.select(Item.shop).where(Item.qty > 1)
    both(Item.select().where(Item.shop.in_(sub) & (Item.qty == 2)))
    both(Item.select(Item, Other.qty).join(Other, on=(Other.id == Item.id)).where(Other.qty > Item.qty))
    cte = Item.select(Item.id, Item.qty).where(Item.qty > 1).cte("big")
    cte2 = Item.select(Item.id).where(Item.name == "x").cte("named")
    both(Item.select(Item.id, cte.c.qty).join(cte, on=(cte.c.id == Item.id))
         .join(cte2, on=(cte2.c.id == Item.id)).with_cte(cte, cte2).where(Item.qty < 9))
    left = Item.select(Item.id).where(Item.qty == 1)
    right = Item.select(Item.id).where(Item.name == "n")
    both((left | right).order_by(SQL("1")))
    both(Item.select().where(Item.id.in_(left.union_all(right) & left)))
    both(Item.select().where(peewee.fn.EXISTS(Shop.select().where(Shop.sid == Item.shop))))


def test_many_node_types_in_one_query():
    """More node types than the per-render kind cache has slots."""
    Shop, Owner, Item = make_models()
    Other = Item.alias("o")
    win = peewee.Window(partition_by=[Item.shop], order_by=[Item.qty.desc(nulls="last")])
    query = (Item
             .select(Item.id, Item.name.alias("n"), peewee.fn.SUM(Item.qty).over(window=win),
                     peewee.Case(None, [(Item.qty > 1, "many")], "few"), Item.price.cast("text"),
                     Value(1), SQL("2"), Item.name.concat("x"), ~Item.active, Other.ratio,
                     peewee.fn.COUNT(peewee.SQL("*")).filter(Item.active == True),  # noqa: E712
                     peewee.NodeList((SQL("a"), SQL("b"))), Shop.sid, Owner.name, Item.created)
             .join(Shop, peewee.JOIN.LEFT_OUTER).switch(Item).join(Owner)
             .join(Other, on=(Other.id == Item.id))
             .where((Item.qty.between(1, 5)) & Item.name.contains("a") & (Item.blob >> None)
                    & Item.shop.in_(["a", "b"]) & (Item.ratio == 1.5) & (Item.owner != 3))
             .group_by(Item.id).having(peewee.fn.MAX(Item.qty) > 1)
             .window(win).order_by(Item.created.desc(), SQL("1")).limit(5).offset(2))
    both(query)
    both(query, peewee.MySQLDatabase(None).get_context_options())


# --------------------------------------------------------------------------- insert row keys


def test_insert_rows_with_keys_that_change_from_row_to_row():
    """Rows pass the field-key check by sharing key objects; these do not."""
    Shop, Owner, Item = make_models()
    fresh = lambda name: "".join(list(name))  # noqa: E731 - an equal key, another object
    both(Item.insert_many([{"name": "a", "qty": 1}, {"qty": 2, "name": "b"},
                           {fresh("name"): "c", fresh("qty"): 3}, {"name": "d", "qty": 4}]))
    both(Item.insert_many([{"name": "a", "qty": 1}, {"name": "b"}, {"qty": 3},
                           {"name": "c", "qty": 4, "ratio": 1.5}, {}, {"name": "e", "qty": 5}]))
    both(Item.insert_many([{"name": "a", "qty": 1}, {Item.name: "b", Item.qty: 2},
                           {"name": "c", Item.qty: 3}, {Tag("name"): "d", "qty": 4},
                           {"name": "e", "qty": 5}]))
    both(Item.insert_many([{Item.name: "a", Item.qty: 1}, {"name": "b", "qty": 2},
                           {"name": "c", "qty": 3}]))
    both(Item.insert_many([{"name": "a", "shop_id": "s"}, {"name": "b", "shop": "t"},
                           {"name": "c", "shop_id": "u"}]))


def test_insert_rows_from_a_generator_of_fresh_dicts():
    Shop, Owner, Item = make_models()
    rows = lambda: ({"".join(["na", "me"]): str(i), "qty": i} for i in range(5))  # noqa: E731
    rufee.configure(fallback=False)
    expected = peewee.Context(**SQLITE).sql(Item.insert_many(rows())).query()
    assert rufee.Context(**SQLITE).sql(Item.insert_many(rows())).query() == expected


def test_insert_rows_with_nodes_and_callable_defaults():
    db = peewee.SqliteDatabase(":memory:")
    ticks = iter(range(100))

    class Thing(peewee.Model):
        name = peewee.CharField()
        n = peewee.IntegerField(default=lambda: next(ticks))
        at = peewee.DateTimeField(null=True)

        class Meta:
            database = db

    def rows():
        return [{"name": "a"}, {"name": peewee.fn.LOWER("B"), "n": 7},
                {"name": "c", "at": SQL("CURRENT_TIMESTAMP")}, {"name": Value("d"), "n": Thing.n + 1}]

    rufee.configure(fallback=False)
    expected = peewee.Context(**SQLITE).sql(Thing.insert_many(rows())).query()
    ticks = iter(range(100))
    assert rufee.Context(**SQLITE).sql(Thing.insert_many(rows())).query() == expected
    both(Thing.insert_many([("a", 1, None), ("b", 2, None)], fields=[Thing.name, Thing.n, Thing.at]))



class HashCounting(peewee.CharField):
    hashes = 0

    def __hash__(self):
        HashCounting.hashes += 1
        return super().__hash__()


def test_insert_hashes_a_field_no_more_often_than_peewee():
    """Skipping lookups by field must not cost hashes of its own."""
    db = peewee.SqliteDatabase(":memory:")

    class Thing(peewee.Model):
        a = HashCounting(null=True)
        b = HashCounting(null=True)

        class Meta:
            database = db

    # (query, the most hashes the render needs): one per lookup by field that
    # is made, or one per field to rule those lookups out, plus one per value
    # looked up in the defaults.
    for build, needed in (
        (lambda: Thing.insert(a="x", b="y"), 2),
        (lambda: Thing.insert({Thing.a: "x", Thing.b: "y"}), 2),
        (lambda: Thing.insert_many([{Thing.a: "x", Thing.b: "y"}, {Thing.a: "z"}]), 5),
        (lambda: Thing.insert_many([{"a": "x", "b": "y"}, {"a": "z", "b": "w"}, {"a": "v"}]), 3),
    ):
        query = build()
        HashCounting.hashes = 0
        expected = peewee.Context(**SQLITE).sql(query).query()
        by_peewee = HashCounting.hashes
        HashCounting.hashes = 0
        assert rufee.Context(**SQLITE).sql(query).query() == expected
        assert HashCounting.hashes <= needed < by_peewee


# --------------------------------------------------------------------------- sources built mid-render


class RefField(peewee.Field):
    """A db_value that returns a column of a table built for the occasion."""

    def db_value(self, value):
        name, alias = value.split(":")
        return peewee.Table(name).alias(alias or None).c.x


@pytest.mark.parametrize("refs", [
    ["a:k", "a:k", "b:z"],
    ["a:", "a:", "b:"],
    ["a:k", "b:k", "a:", "c:z", "a:k", "c:"],
])
def test_tables_built_and_dropped_during_a_render(refs):
    """A freed table's address may be reused by another one: aliases go by
    the table, not by where it was."""
    db = peewee.SqliteDatabase(":memory:")

    class Thing(peewee.Model):
        r = RefField()

        class Meta:
            database = db

    both(Thing.select(Thing.id).where(Thing.r.in_(refs)))


def test_renders_interleaved_on_one_thread_keep_their_own_iterators():
    """Two greenlets render at once and switch inside a generator; the one
    that falls back must give peewee exactly the items it read itself."""
    greenlet = pytest.importorskip("greenlet")

    class Unknown(peewee.Node):
        def __sql__(self, ctx):
            return ctx.literal("UNK")

    t = peewee.Table("t")
    tasks = {}

    def build_a(switch):
        def second():
            yield 2
            if switch:
                tasks["b"].switch()
            yield 3
        return (t.select(t.c.id).where(SQL("a = ?", (x for x in [1])))
                .where(SQL("b = ? AND c = ?", second())).order_by(Unknown()))

    def build_b(switch):
        def params():
            yield 1
            if switch:
                tasks["a"].switch()
            yield 2
        return t.select(t.c.id).where(SQL("a = ? AND b = ?", params()))

    out = {}
    rufee.configure(mode="rust", fallback=True)
    tasks["a"] = greenlet.greenlet(
        lambda: out.__setitem__("a", rufee.Context(**SQLITE).sql(build_a(True)).query()))
    tasks["b"] = greenlet.greenlet(
        lambda: out.__setitem__("b", rufee.Context(**SQLITE).sql(build_b(True)).query()))
    tasks["a"].switch()
    while not (tasks["a"].dead and tasks["b"].dead):
        (tasks["b"] if not tasks["b"].dead else tasks["a"]).switch()
    assert out["a"] == peewee.Context(**SQLITE).sql(build_a(False)).query()
    assert out["b"] == peewee.Context(**SQLITE).sql(build_b(False)).query()
