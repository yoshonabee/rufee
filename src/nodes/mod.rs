//! Node dispatch: the Rust equivalent of `Context.sql(obj)` → `obj.__sql__(ctx)`.
//!
//! Each family lives in its own module so node types can be added without
//! touching the others. Anything not matched raises `Unsupported`.

use std::cell::{Cell, RefCell};

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::PyType;

use crate::classes::{is_model, isa, PtrMap};
use crate::ctx::{Converter, Ctx};

pub mod basic;
pub mod function;
pub mod json;
pub mod postgres;
pub mod query;
pub mod source;
pub mod write;

/// What `Context.sql()` would do with an object, decided once per exact
/// Python type and cached. peewee never overrides `__instancecheck__`, so the
/// exact type fully determines the `isinstance` chain below.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Kind {
    FieldAlias,
    StringExpression,
    CompositeKey,
    Field,
    Expression,
    Entity,
    Sql,
    Value,
    Column,
    NodeList,
    Alias,
    Ordering,
    Negated,
    Cast,
    BindTo,
    BitwiseNegated,
    ValueLiterals,
    QualifiedNames,
    Function,
    Case,
    NoopModelSelect,
    Select,
    CompoundSelect,
    Insert,
    Update,
    Delete,
    RawQuery,
    Table,
    Join,
    ModelAlias,
    ModelInstance,
    ValuesList,
    Cte,
    Window,
    WindowAlias,
    InFunction,
    ForUpdate,
    Star,
    NamespaceAttribute,
    JsonPath,
    /// `playhouse.sqlite_ext.JSONPath` / `JSONBPath`, found through
    /// `sys.modules` so the module is never imported by rufee itself.
    SqliteJsonPath,
    SqliteJsonbPath,
    /// `playhouse.postgres_ext` nodes, found through `sys.modules` likewise.
    Postgres(postgres::PgKind),
    /// `BitField.flag()`'s descriptor: a class defined inside a method, so it
    /// cannot be imported; recognised by name and shape.
    FlagDescriptor,
    UnknownNode,
    ModelClass,
    Context,
    Plain,
}

thread_local! {
    // type pointer -> kind; the Py<PyType> keeps the type object alive so the
    // pointer can never be reused by a different class.
    static KINDS: RefCell<PtrMap<(Kind, Traits, Py<PyType>)>> = RefCell::new(PtrMap::default());
}

/// `isinstance` answers the renderer asks of a node again and again, decided
/// with its `Kind` once per exact type. Only meaningful for a type that is a
/// `Node` (any kind but `Plain`, `ModelClass` and `Context`).
#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub struct Traits {
    pub wrapped_node: bool,
    pub field: bool,
    pub foreign_key_field: bool,
}

/// The kinds of a render's node types, in front of the per-thread map: a
/// query uses a dozen types or so, and a slot here is read without the
/// thread-local access and the hashing. Types listed in the map are never
/// freed, so an address stays the type it was.
pub struct KindCache([Cell<(usize, Kind, Traits)>; KIND_SLOTS]);

const KIND_SLOTS: usize = 32;

impl Default for KindCache {
    fn default() -> Self {
        KindCache(std::array::from_fn(|_| {
            Cell::new((0, Kind::Plain, Traits::default()))
        }))
    }
}

#[inline]
fn kind_slot(key: usize) -> usize {
    ((key as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15) >> 59) as usize
}

#[inline]
fn kind_of<'py>(ctx: &Ctx<'py>, obj: &Bound<'py, PyAny>) -> PyResult<(Kind, Traits)> {
    let key = obj.get_type_ptr() as usize;
    let slot = &ctx.kinds.0[kind_slot(key)];
    let (seen, kind, traits) = slot.get();
    if seen == key {
        return Ok((kind, traits));
    }
    let (kind, traits) = kind_of_type(ctx, obj, key)?;
    slot.set((key, kind, traits));
    Ok((kind, traits))
}

fn kind_of_type<'py>(
    ctx: &Ctx<'py>,
    obj: &Bound<'py, PyAny>,
    key: usize,
) -> PyResult<(Kind, Traits)> {
    if let Some(k) = KINDS.with(|m| m.borrow().get(&key).map(|(k, t, _)| (*k, *t))) {
        return Ok(k);
    }
    let k = classify(ctx, obj)?;
    let c = ctx.c;
    let traits = Traits {
        wrapped_node: isa(obj, &c.wrapped_node)?,
        field: isa(obj, &c.field)?,
        foreign_key_field: isa(obj, &c.foreign_key_field)?,
    };
    KINDS.with(|m| {
        m.borrow_mut()
            .insert(key, (k, traits, obj.get_type().unbind()))
    });
    Ok((k, traits))
}

/// `(isinstance(obj, WrappedNode), isinstance(obj, Field),
/// isinstance(obj, ForeignKeyField))`. A `Node` is answered from the cache of
/// its type, like its dispatch; anything else is asked.
pub fn node_traits<'py>(ctx: &Ctx<'py>, obj: &Bound<'py, PyAny>) -> PyResult<Traits> {
    if crate::classes::is_plain_scalar(obj) {
        return Ok(Traits::default());
    }
    let (kind, traits) = kind_of(ctx, obj)?;
    if !matches!(kind, Kind::Plain | Kind::ModelClass | Kind::Context) {
        return Ok(traits);
    }
    let c = ctx.c;
    Ok(Traits {
        wrapped_node: isa(obj, &c.wrapped_node)?,
        field: isa(obj, &c.field)?,
        foreign_key_field: isa(obj, &c.foreign_key_field)?,
    })
}

/// The `isinstance` chain, run once per type. Subclasses precede their bases.
fn classify<'py>(ctx: &Ctx<'py>, obj: &Bound<'py, PyAny>) -> PyResult<Kind> {
    let c = ctx.c;
    if isa(obj, &c.node)? {
        let table: &[(&Py<PyAny>, Kind)] = &[
            (&c.field_alias, Kind::FieldAlias),
            (&c.composite_key, Kind::CompositeKey),
            (&c.field, Kind::Field),
            (&c.string_expression, Kind::StringExpression),
            (&c.expression, Kind::Expression),
            (&c.entity, Kind::Entity),
            (&c.sql, Kind::Sql),
            (&c.value, Kind::Value),
            (&c.column, Kind::Column),
            (&c.node_list, Kind::NodeList),
            (&c.alias, Kind::Alias),
            (&c.ordering, Kind::Ordering),
            (&c.negated, Kind::Negated),
            (&c.cast, Kind::Cast),
            (&c.bind_to, Kind::BindTo),
            (&c.bitwise_negated, Kind::BitwiseNegated),
            (&c.value_literals, Kind::ValueLiterals),
            (&c.qualified_names, Kind::QualifiedNames),
            (&c.function, Kind::Function),
            (&c.case, Kind::Case),
            (&c.noop_model_select, Kind::NoopModelSelect),
            (&c.select, Kind::Select),
            (&c.compound_select_query, Kind::CompoundSelect),
            (&c.insert, Kind::Insert),
            (&c.update, Kind::Update),
            (&c.delete, Kind::Delete),
            (&c.raw_query, Kind::RawQuery),
            (&c.table, Kind::Table),
            (&c.join, Kind::Join),
            (&c.model_alias, Kind::ModelAlias),
            (&c.model, Kind::ModelInstance),
            (&c.values_list, Kind::ValuesList),
            (&c.cte, Kind::Cte),
            (&c.window, Kind::Window),
            (&c.window_alias, Kind::WindowAlias),
            (&c.in_function, Kind::InFunction),
            (&c.for_update, Kind::ForUpdate),
            (&c.star, Kind::Star),
            (&c.namespace_attribute, Kind::NamespaceAttribute),
            (&c.json_path, Kind::JsonPath),
        ];
        for (cls, kind) in table {
            if isa(obj, cls)? {
                return Ok(*kind);
            }
        }
        if let Some(jsonb) = json::sqlite_json_path_kind(obj)? {
            return Ok(if jsonb {
                Kind::SqliteJsonbPath
            } else {
                Kind::SqliteJsonPath
            });
        }
        if let Some(pg) = postgres::kind(obj)? {
            return Ok(Kind::Postgres(pg));
        }
        if obj.get_type().name()? == "FlagDescriptor"
            && obj.hasattr(intern!(obj.py(), "_field"))?
            && obj.hasattr(intern!(obj.py(), "_value"))?
        {
            return Ok(Kind::FlagDescriptor);
        }
        return Ok(Kind::UnknownNode);
    }
    if is_model(obj, c)? {
        return Ok(Kind::ModelClass);
    }
    if isa(obj, &c.context)? {
        return Ok(Kind::Context);
    }
    Ok(Kind::Plain)
}

pub fn render<'py>(ctx: &mut Ctx<'py>, obj: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    // Most plain values are of a handful of builtin types: no cache lookup.
    if crate::classes::is_plain_scalar(obj) {
        return basic::value_of(ctx, obj, Converter::Default, true);
    }
    match kind_of(ctx, obj)?.0 {
        Kind::FieldAlias => source::field_alias(ctx, obj),
        Kind::CompositeKey => source::composite_key(ctx, obj),
        Kind::Field => source::field(ctx, obj),
        Kind::StringExpression => basic::string_expression(ctx, obj),
        Kind::Expression => basic::expression(ctx, obj),
        Kind::Entity => basic::entity(ctx, obj),
        Kind::Sql => basic::sql(ctx, obj),
        Kind::Value => basic::value(ctx, obj),
        Kind::Column => basic::column(ctx, obj),
        Kind::NodeList => basic::node_list(ctx, obj),
        Kind::Alias => basic::alias(ctx, obj),
        Kind::Ordering => basic::ordering(ctx, obj),
        Kind::Negated => basic::negated(ctx, obj),
        Kind::Cast => basic::cast(ctx, obj),
        Kind::BindTo => basic::bind_to(ctx, obj),
        Kind::BitwiseNegated => basic::bitwise_negated(ctx, obj),
        Kind::ValueLiterals => basic::value_literals(ctx, obj),
        Kind::QualifiedNames => basic::qualified_names(ctx, obj),
        Kind::Function => function::function(ctx, obj),
        Kind::Case => function::case(ctx, obj),
        Kind::NoopModelSelect => query::noop_model_select(ctx, obj),
        Kind::Select => query::select(ctx, obj),
        Kind::CompoundSelect => query::compound_select(ctx, obj),
        Kind::Insert => write::insert(ctx, obj),
        Kind::Update => write::update(ctx, obj),
        Kind::Delete => write::delete(ctx, obj),
        Kind::RawQuery => query::raw_query(ctx, obj),
        Kind::Table => source::table(ctx, obj),
        Kind::Join => source::join(ctx, obj),
        Kind::ModelAlias => source::model_alias(ctx, obj),
        Kind::ModelInstance => source::model_instance(ctx, obj),
        Kind::ValuesList => source::values_list(ctx, obj),
        Kind::Cte => source::cte(ctx, obj),
        Kind::Window => function::window(ctx, obj),
        Kind::WindowAlias => function::window_alias(ctx, obj),
        Kind::InFunction => function::in_function(ctx, obj),
        Kind::ForUpdate => query::for_update(ctx, obj),
        Kind::Star => basic::star(ctx, obj),
        Kind::NamespaceAttribute => basic::namespace_attribute(ctx, obj),
        Kind::JsonPath => json::json_path(ctx, obj),
        Kind::SqliteJsonPath => json::sqlite_json_path(ctx, obj, false),
        Kind::SqliteJsonbPath => json::sqlite_json_path(ctx, obj, true),
        Kind::Postgres(pg) => postgres::render(ctx, obj, pg),
        Kind::FlagDescriptor => {
            // FlagDescriptor.__sql__: ctx.sql(self._field.bin_and(self._value) != 0)
            let field = obj.getattr(intern!(py, "_field"))?;
            let value = obj.getattr(intern!(py, "_value"))?;
            let expr = field
                .call_method1(intern!(py, "bin_and"), (value,))?
                .call_method1(intern!(py, "__ne__"), (0,))?;
            ctx.sql(&expr)
        }
        Kind::UnknownNode => Err(ctx.unsupported(&format!("node type {}", obj.get_type().name()?))),
        Kind::ModelClass => {
            // Context.sql(): a Model class renders as its table.
            let table = ctx.model_table(obj)?;
            ctx.sql(&table)
        }
        Kind::Context => {
            // Context.__sql__: splice a pre-rendered peewee context.
            let parts: Vec<String> = obj.getattr(intern!(py, "_sql"))?.extract()?;
            ctx.sql.push_str(&parts.concat());
            let values: Vec<Py<PyAny>> = obj.getattr(intern!(py, "_values"))?.extract()?;
            ctx.values.extend(values);
            Ok(())
        }
        // Plain Python value: Context.sql(Value(obj)).
        Kind::Plain => basic::value_of(ctx, obj, Converter::Default, true),
    }
}
