//! Tables, joins, models, fields — the "source" side of a query.

use pyo3::intern;
use pyo3::prelude::*;

use crate::classes::{SCOPE_COLUMN, SCOPE_NORMAL, SCOPE_SOURCE, SCOPE_VALUES};
use crate::ctx::{Converter, Ctx, Over};
use crate::nodes::basic;

/// `if self._alias: ctx.alias_manager[self] = self._alias`.
fn set_explicit_alias<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let explicit = node.getattr(intern!(ctx.py, "_alias"))?;
    if explicit.is_truthy()? {
        ctx.aliases.set(node, explicit.extract::<&str>()?)?;
    }
    Ok(())
}

// Table.__sql__
//
// `Source.apply_alias` / `apply_column` store `_alias` again before they read
// the alias back; `_alias` is stored once here, which leaves the same mapping.
pub fn table<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let scope = ctx.scope();
    if scope == SCOPE_VALUES {
        // Return the quoted table name.
        return ctx.entity_path(&node.getattr(intern!(py, "_path"))?);
    }
    let settled = ctx.aliases.settled(node);
    if !settled {
        set_explicit_alias(ctx, node)?;
    }
    if scope == SCOPE_SOURCE {
        // Define the table and its alias.
        ctx.entity_path(&node.getattr(intern!(py, "_path"))?)?;
        ctx.literal(" AS ");
    }
    // Otherwise refer to the table by its alias.
    ctx.alias_entity(node)?;
    if !settled {
        ctx.aliases.settle(node);
    }
    Ok(())
}

// Join.__sql__
pub fn join<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let lhs = node.getattr(intern!(py, "lhs"))?;
    let rhs = node.getattr(intern!(py, "rhs"))?;
    let join_type = node.getattr(intern!(py, "join_type"))?;
    let join_type: &str = join_type.extract()?;
    ctx.sql(&lhs)?;
    ctx.literal(" ");
    ctx.literal(join_type);
    ctx.literal(" ");
    ctx.sql(&rhs)?;
    let on = node.getattr(intern!(py, "_on"))?;
    if !on.is_none() {
        ctx.literal(" ON ");
        ctx.sql(&on)?;
    }
    Ok(())
}

// ValuesList.__sql__
pub fn values_list<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    set_explicit_alias(ctx, node)?;
    let scope = ctx.scope();
    if scope == SCOPE_SOURCE || scope == SCOPE_NORMAL {
        // `[EnclosedNodeList(row) for row in self._values]`
        let rows = ctx.iter_input(&node.getattr(intern!(py, "_values"))?)?;
        // peewee 4: an operand (`x IN (VALUES ...)`) keeps its parentheses
        // even when the enclosing Expression already wrote one.
        let parens = !ctx.state.parentheses || ctx.state.flags.in_expr;
        ctx.with(Over::default().parens(parens), |ctx| {
            ctx.literal("VALUES ");
            // CommaNodeList([EnclosedNodeList(row) for row in values])
            ctx.with(Over::default().parens(false), |ctx| {
                let n = rows.len();
                for (i, row) in rows.iter().enumerate() {
                    let items = ctx.seq_input(row)?;
                    basic::enclosed_items(ctx, &items)?;
                    if i + 1 < n {
                        ctx.literal(", ");
                    }
                }
                Ok(())
            })
        })?;
        // The SELECT list and ON clauses are SCOPE_SOURCE too.
        let is_operand = ctx.state.flags.in_expr || ctx.state.flags.in_projection;
        if scope == SCOPE_SOURCE && !is_operand {
            ctx.literal(" AS ");
            ctx.alias_entity(node)?;
            let columns = node.getattr(intern!(py, "_columns"))?;
            if columns.is_truthy()? {
                // Any iterable, as `[Entity(c) for c in self._columns]`.
                let names: Vec<String> = ctx
                    .iter_input(&columns)?
                    .iter()
                    .map(|c| c.extract::<String>())
                    .collect::<PyResult<_>>()?;
                ctx.with(Over::default().parens(true), |ctx| {
                    let n = names.len();
                    for (i, name) in names.iter().enumerate() {
                        ctx.entity(&[name])?;
                        if i + 1 < n {
                            ctx.literal(", ");
                        }
                    }
                    Ok(())
                })?;
            }
        }
        return Ok(());
    }
    ctx.alias_entity(node)
}

// CTE.__sql__
pub fn cte<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let alias = node.getattr(intern!(py, "_alias"))?;
    let alias: &str = alias.extract()?;
    if ctx.scope() != crate::classes::SCOPE_CTE {
        return ctx.entity(&[alias]);
    }
    ctx.with_alias_scope(|ctx| {
        ctx.aliases.set(node, alias)?;
        ctx.entity(&[alias])?;
        let columns = node.getattr(intern!(py, "_columns"))?;
        if columns.is_truthy()? {
            ctx.literal(" ");
            basic::enclosed_list(ctx, &columns)?;
        }
        ctx.literal(" AS ");
        let materialized = node.getattr(intern!(py, "_materialized"))?;
        if materialized.is_truthy()? {
            ctx.literal("MATERIALIZED ");
        } else if !materialized.is_none() {
            // `elif self._materialized is False`
            ctx.literal("NOT MATERIALIZED ");
        }
        let query = node.getattr(intern!(py, "_query"))?;
        ctx.with(Over::default().scope(SCOPE_NORMAL).parens(true), |ctx| {
            ctx.sql(&query)
        })
    })
}

// Field.__sql__ → ctx.sql(Column(model._meta.table, column_name))
pub fn field<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let column_name = node.getattr(intern!(py, "column_name"))?;
    let column_name: &str = column_name.extract()?;
    if ctx.scope() == SCOPE_VALUES {
        return ctx.entity(&[column_name]);
    }
    let table = ctx.model_table(&node.getattr(intern!(py, "model"))?)?;
    ctx.with(Over::default().scope(SCOPE_COLUMN), |ctx| {
        ctx.sql(&table)?;
        ctx.literal(".");
        ctx.entity(&[column_name])
    })
}

// FieldAlias.__sql__ → ctx.sql(Column(self.source, self.field.column_name))
pub fn field_alias<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let column_name = node
        .getattr(intern!(py, "field"))?
        .getattr(intern!(py, "column_name"))?;
    let column_name: &str = column_name.extract()?;
    if ctx.scope() == SCOPE_VALUES {
        return ctx.entity(&[column_name]);
    }
    let source = node.getattr(intern!(py, "source"))?;
    ctx.with(Over::default().scope(SCOPE_COLUMN), |ctx| {
        ctx.sql(&source)?;
        ctx.literal(".");
        ctx.entity(&[column_name])
    })
}

// CompositeKey.__sql__
pub fn composite_key<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let parens = ctx.scope() != SCOPE_SOURCE;
    let fields = node
        .getattr(intern!(py, "model"))?
        .getattr(intern!(py, "_meta"))?
        .getattr(intern!(py, "fields"))?;
    let names: Vec<String> = node.getattr(intern!(py, "field_names"))?.extract()?;
    let mut items = Vec::with_capacity(names.len());
    for n in &names {
        items.push(fields.get_item(n)?);
    }
    basic::render_list(ctx, &items, ", ", parens)
}

// ModelAlias.__sql__
pub fn model_alias<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let model = node.getattr(intern!(py, "model"))?;
    if ctx.scope() == SCOPE_VALUES {
        return ctx.sql(&model);
    }
    let alias = node.getattr(intern!(py, "alias"))?;
    if alias.is_truthy()? {
        ctx.aliases.set(node, alias.extract::<&str>()?)?;
    }
    if ctx.scope() == SCOPE_SOURCE {
        let entity = model
            .getattr(intern!(py, "_meta"))?
            .getattr(intern!(py, "entity"))?;
        ctx.sql(&entity)?;
        ctx.literal(" AS ");
    }
    ctx.alias_entity(node)
}

// Model.__sql__ (an *instance* used as a value)
pub fn model_instance<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    if ctx.state.flags.is_fk_expr {
        if let Some(conv) = ctx.state.flags.converter.callable(py)? {
            // try: ctx.sql(Value(self, converter=ctx.state.converter))
            // except (TypeError, ValueError): pass
            match ctx.value(node, Converter::Fn(&conv), true) {
                Ok(()) => return Ok(()),
                Err(e)
                    if e.is_instance_of::<pyo3::exceptions::PyTypeError>(py)
                        || e.is_instance_of::<pyo3::exceptions::PyValueError>(py) => {}
                Err(e) => return Err(e),
            }
        }
    }
    let pk = node
        .getattr(intern!(py, "_meta"))?
        .getattr(intern!(py, "primary_key"))?;
    let pk_name: String = pk.getattr(intern!(py, "name"))?.extract()?;
    let v = node.getattr(pk_name.as_str())?;
    let db_value = pk.getattr(intern!(py, "db_value"))?;
    ctx.value(&v, Converter::Fn(&db_value), true)
}
