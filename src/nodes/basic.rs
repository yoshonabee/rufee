//! Expressions, values, entities and the small wrapper nodes.

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyFrozenSet, PyList, PySet, PyTuple};

use crate::classes::{is_node, is_plain_scalar, isa, SCOPE_COLUMN, SCOPE_SOURCE, SCOPE_VALUES};
use crate::convert;
use crate::ctx::{Conv, Converter, Ctx, Over};
use crate::nodes::node_traits;

/// `Value(value, converter, unpack=True)` rendered without building the node:
/// multi-part values become `EnclosedNodeList`, scalars go to `ctx.value()`.
pub fn value_of<'py>(
    ctx: &mut Ctx<'py>,
    v: &Bound<'py, PyAny>,
    conv: Converter<'_, 'py>,
    unpack: bool,
) -> PyResult<()> {
    if unpack && is_multi(ctx, v)? {
        // `Value.__init__`: `for item in self.value` (a generator is read here).
        let mut items = ctx.iter_input(v)?;
        if items.is_empty() {
            ctx.literal("()");
            return Ok(());
        }
        // peewee reaches this through `EnclosedNodeList(self.values)`, so the
        // hack in its constructor applies here too. It shows up for a
        // one-element tuple holding an expression — `where((a | b,))`, usually
        // a stray trailing comma — which otherwise gains a paren level.
        if let Some(flat) = lone_flat_expression(ctx, &items)? {
            items[0] = flat;
        }
        return ctx.with(Over::default().parens(true), |ctx| {
            let n = items.len();
            for (i, item) in items.iter().enumerate() {
                if is_node(item, ctx.c)? {
                    ctx.sql(item)?;
                } else {
                    // Value(item, self.converter): nested Values are not unpacked again
                    // unless they are themselves multi (peewee recurses via Value()).
                    value_of(ctx, item, reborrow(&conv), true)?;
                }
                if i + 1 < n {
                    ctx.literal(", ");
                }
            }
            Ok(())
        });
    }
    ctx.value(v, conv, true)
}

fn reborrow<'a, 'py>(c: &Converter<'a, 'py>) -> Converter<'a, 'py> {
    match c {
        Converter::Default => Converter::Default,
        Converter::NoConvert => Converter::NoConvert,
        Converter::Fn(f) => Converter::Fn(f),
    }
}

/// peewee's `multi_types = (list, tuple, frozenset, set, range, types.GeneratorType)`.
///
/// Other iterators (`map`, `zip`, `iter(...)`) are not multi: peewee passes
/// them through as a single parameter.
pub fn is_multi(ctx: &Ctx<'_>, v: &Bound<'_, PyAny>) -> PyResult<bool> {
    if is_plain_scalar(v) {
        return Ok(false);
    }
    Ok(v.is_instance_of::<PyList>()
        || v.is_instance_of::<PyTuple>()
        || v.is_instance_of::<PySet>()
        || v.is_instance_of::<PyFrozenSet>()
        || isa(v, &ctx.c.range)?
        || isa(v, &ctx.c.generator)?)
}

/// Turn a Python `Value.converter` attribute into a `Converter` argument.
pub fn converter_arg<'a, 'py>(conv: &'a Bound<'py, PyAny>) -> Converter<'a, 'py> {
    if conv.is_none() {
        Converter::Default
    } else if conv.is_truthy().unwrap_or(false) {
        Converter::Fn(conv)
    } else {
        Converter::NoConvert
    }
}

// Value.__sql__
pub fn value<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    if node.getattr(intern!(py, "multi"))?.is_truthy()? {
        let values = node.getattr(intern!(py, "values"))?;
        return enclosed_list(ctx, &values);
    }
    let v = node.getattr(intern!(py, "value"))?;
    let conv = node.getattr(intern!(py, "converter"))?;
    ctx.value(&v, converter_arg(&conv), true)
}

// ValueLiterals.__sql__
pub fn value_literals<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let inner = node.getattr(intern!(py, "node"))?;
    ctx.with(Over::default().value_literals(true), |ctx| ctx.sql(&inner))
}

// Entity.__sql__ — `_path` parts are stored raw; each is escaped (opening
// quote char doubled into the quote pair) and wrapped at render time.
pub fn entity<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let path = node.getattr(intern!(py, "_path"))?;
    if let Ok(tuple) = path.cast_exact::<PyTuple>() {
        for (i, part) in tuple.iter().enumerate() {
            if i > 0 {
                ctx.sql.push('.');
            }
            ctx.quoted_part(part.cast::<pyo3::types::PyString>()?.to_str()?);
        }
        return Ok(());
    }
    for (i, part) in path.try_iter()?.enumerate() {
        if i > 0 {
            ctx.sql.push('.');
        }
        ctx.quoted_part(part?.cast::<pyo3::types::PyString>()?.to_str()?);
    }
    Ok(())
}

// SQL.__sql__
pub fn sql<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let s = node.getattr(intern!(py, "sql"))?;
    ctx.literal(s.extract::<&str>()?);
    let params = node.getattr(intern!(py, "params"))?;
    if params.is_truthy()? {
        // `for param in self.params`
        for p in ctx.iter_input(&params)? {
            ctx.value(&p, Converter::NoConvert, false)?;
        }
    }
    Ok(())
}

// Column.__sql__
pub fn column<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let name = node.getattr(intern!(py, "name"))?;
    let name: &str = name.extract()?;
    if ctx.scope() == SCOPE_VALUES {
        return ctx.entity(&[name]);
    }
    let source = node.getattr(intern!(py, "source"))?;
    ctx.with(Over::default().scope(SCOPE_COLUMN), |ctx| {
        ctx.sql(&source)?;
        ctx.literal(".");
        ctx.entity(&[name])
    })
}

// Alias.__sql__
pub fn alias<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let a = node.getattr(intern!(py, "_alias"))?;
    let a: &str = a.extract()?;
    if ctx.scope() == SCOPE_SOURCE {
        let inner = node.getattr(intern!(py, "node"))?;
        ctx.sql(&inner)?;
        ctx.literal(" AS ");
    }
    ctx.entity(&[a])
}

// BindTo.__sql__
pub fn bind_to<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let inner = node.getattr(intern!(py, "node"))?;
    ctx.sql(&inner)
}

// Negated.__sql__
pub fn negated<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    ctx.literal("NOT ");
    let inner = node.getattr(intern!(py, "node"))?;
    ctx.sql(&inner)
}

// BitwiseNegated.__sql__
pub fn bitwise_negated<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let op = node.getattr(intern!(py, "op"))?;
    op.extract::<&str>()?;
    let op_sql = map_operation(ctx, &op)?;
    ctx.literal(op_sql.extract::<&str>()?);
    let inner = node.getattr(intern!(py, "node"))?;
    ctx.sql(&inner)
}

/// `ctx.state.operations.get(op, op)` when the dialect maps operators: the
/// mapped operator, or `op` itself. `op` is a `str`.
pub fn map_operation<'py>(ctx: &Ctx<'py>, op: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    if let Some(ops) = &ctx.dialect.operations {
        if let Some(v) = ops.bind(ctx.py).get_item(op)? {
            if !v.is_none() {
                return Ok(v);
            }
        }
    }
    Ok(op.clone())
}

// Cast.__sql__
pub fn cast<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    ctx.literal("CAST(");
    let inner = node.getattr(intern!(py, "node"))?;
    ctx.sql(&inner)?;
    let as_type: String = node.getattr(intern!(py, "_cast"))?.extract()?;
    ctx.literal(&format!(" AS {})", as_type));
    Ok(())
}

// Ordering.__sql__
pub fn ordering<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let nulls = node.getattr(intern!(py, "nulls"))?;
    let has_nulls = nulls.is_truthy()?;
    let nulls_ordering = ctx.dialect.nulls_ordering;
    if has_nulls && !nulls_ordering {
        // ctx.sql(self._null_ordering_case(self.nulls)).literal(', ')
        let case = node.call_method1("_null_ordering_case", (&nulls,))?;
        ctx.sql(&case)?;
        ctx.literal(", ");
    }
    let inner = node.getattr(intern!(py, "node"))?;
    ctx.sql(&inner)?;
    let collation = node.getattr(intern!(py, "collation"))?;
    if collation.is_truthy()? {
        ctx.literal(&format!(" COLLATE {}", collation.extract::<String>()?));
    }
    let direction = node.getattr(intern!(py, "direction"))?;
    ctx.literal(" ");
    ctx.literal(direction.extract::<&str>()?);
    if has_nulls && nulls_ordering {
        ctx.literal(&format!(" NULLS {}", nulls.extract::<String>()?));
    }
    Ok(())
}

// Expression.__sql__
/// `StringExpression.__sql__`: on dialects with `use_concat_function`
/// (MySQL, where `||` is logical OR), `a || b` renders as `CONCAT(a, b)`.
pub fn string_expression<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    if ctx.dialect.use_concat_function {
        let op = node.getattr(intern!(py, "op"))?;
        if op.eq(intern!(py, "||"))? {
            let args = (
                node.getattr(intern!(py, "lhs"))?,
                node.getattr(intern!(py, "rhs"))?,
            );
            let func = ctx.c.function.bind(py).call1(("CONCAT", args))?;
            return ctx.sql(&func);
        }
    }
    expression(ctx, node)
}

pub fn expression<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let c = ctx.c;
    let lhs = node.getattr(intern!(py, "lhs"))?;
    let op_obj = node.getattr(intern!(py, "op"))?;
    let op: &str = op_obj.extract()?;
    let rhs = node.getattr(intern!(py, "rhs"))?;
    let flat = node.getattr(intern!(py, "flat"))?.is_truthy()?;

    let mut over = Over::default().parens(!flat).in_expr(true);

    // Unwrap the lhs to find a Field and pick its converter.
    let mut inner = lhs.clone();
    let mut traits = node_traits(ctx, &lhs)?;
    if traits.wrapped_node {
        inner = lhs.call_method0("unwrap")?;
        traits = node_traits(ctx, &inner)?;
    }
    let raw_coerce = lhs
        .getattr(intern!(py, "_coerce"))
        .map(|v| v.is_truthy().unwrap_or(true))
        .unwrap_or(true);
    if traits.field && raw_coerce {
        // `converter = node.db_value`
        let converter = if convert::stock_db_value(&inner, c)? {
            Conv::Field {
                field: inner.unbind(),
                plan: None,
            }
        } else {
            Conv::Callable(inner.getattr(intern!(py, "db_value"))?.unbind())
        };
        over = over
            .converter(converter)
            .is_fk_expr(traits.foreign_key_field);
    } else {
        over = over.converter(Conv::None);
    }

    let op_sql = map_operation(ctx, &op_obj)?;
    let op_sql: &str = op_sql.extract()?;
    let op_in = op == "IN" || op == "NOT IN";

    ctx.with(over, |ctx| {
        if op_in && rhs_renders_empty(ctx, &rhs)? {
            ctx.literal(if op == "IN" { "0 = 1" } else { "1 = 1" });
            return Ok(());
        }
        ctx.sql(&lhs)?;
        ctx.literal(" ");
        ctx.literal(op_sql);
        ctx.literal(" ");
        if rhs.is_none() && (op == "IS" || op == "IS NOT") {
            ctx.literal("NULL");
            return Ok(());
        }
        ctx.sql(&rhs)
    })
}

/// `Expression._is_rhs_empty(rhs, ctx)`:
///
/// ```text
/// if isinstance(rhs, multi_types): return not bool(rhs)
/// elif isinstance(rhs, Value): return rhs.multi and not rhs.values
/// else: return ctx.as_new().parse(rhs)[0] == '()'
/// ```
///
/// Only the last case renders anything. A collection or a `Value` is decided
/// without rendering (or converting) its items, so neither is read twice; a
/// generator is always truthy, so it is not consumed here either.
fn rhs_renders_empty<'py>(ctx: &Ctx<'py>, rhs: &Bound<'py, PyAny>) -> PyResult<bool> {
    if is_multi(ctx, rhs)? {
        return Ok(!rhs.is_truthy()?);
    }
    if isa(rhs, &ctx.c.value)? {
        let py = ctx.py;
        return Ok(rhs.getattr(intern!(py, "multi"))?.is_truthy()?
            && !rhs.getattr(intern!(py, "values"))?.is_truthy()?);
    }
    let mut probe = ctx.as_new()?;
    probe.sql(rhs)?;
    Ok(probe.sql == "()")
}

// NodeList.__sql__
pub fn node_list<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let nodes = node.getattr(intern!(py, "nodes"))?;
    let glue = node.getattr(intern!(py, "glue"))?;
    let glue: &str = glue.extract()?;
    let parens = node.getattr(intern!(py, "parens"))?.is_truthy()?;
    let items = ctx.seq_input(&nodes)?;
    render_list(ctx, &items, glue, parens)
}

pub fn render_list<'py>(
    ctx: &mut Ctx<'py>,
    items: &[Bound<'py, PyAny>],
    glue: &str,
    parens: bool,
) -> PyResult<()> {
    if items.is_empty() {
        if parens {
            ctx.literal("()");
        }
        return Ok(());
    }
    ctx.with(Over::default().parens(parens), |ctx| {
        let n = items.len();
        for (i, item) in items.iter().enumerate() {
            ctx.sql(item)?;
            if i + 1 < n {
                ctx.literal(glue);
            }
        }
        Ok(())
    })
}

/// `CommaNodeList(nodes)` from a Python iterable.
pub fn comma_list<'py>(ctx: &mut Ctx<'py>, nodes: &Bound<'py, PyAny>) -> PyResult<()> {
    let items = ctx.seq_input(nodes)?;
    render_list(ctx, &items, ", ", false)
}

/// `EnclosedNodeList(nodes)` from a Python iterable.
pub fn enclosed_list<'py>(ctx: &mut Ctx<'py>, nodes: &Bound<'py, PyAny>) -> PyResult<()> {
    let items = ctx.seq_input(nodes)?;
    enclosed_items(ctx, &items)
}

/// peewee's `NodeList.__init__` "avoid double parentheses" hack: inside a
/// parenthesised list, a lone non-flat `Expression` is cloned with
/// `flat = True` so it does not add a second pair of parentheses. Returns the
/// clone when the hack applies, `None` when the list renders as-is.
pub fn lone_flat_expression<'py>(
    ctx: &Ctx<'py>,
    items: &[Bound<'py, PyAny>],
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let [item] = items else { return Ok(None) };
    if is_plain_scalar(item)
        || !isa(item, &ctx.c.expression)?
        || item.getattr(intern!(ctx.py, "flat"))?.is_truthy()?
    {
        return Ok(None);
    }
    let clone = item.call_method0(intern!(ctx.py, "clone"))?;
    clone.setattr(intern!(ctx.py, "flat"), true)?;
    Ok(Some(clone))
}

/// `EnclosedNodeList` including the hack above.
pub fn enclosed_items<'py>(ctx: &mut Ctx<'py>, items: &[Bound<'py, PyAny>]) -> PyResult<()> {
    if let Some(flat) = lone_flat_expression(ctx, items)? {
        return render_list(ctx, &[flat], ", ", true);
    }
    render_list(ctx, items, ", ", true)
}

// Star.__sql__
pub fn star<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let source = node.getattr(intern!(py, "source"))?;
    ctx.with(Over::default().scope(SCOPE_COLUMN), |ctx| ctx.sql(&source))?;
    ctx.literal(".*");
    Ok(())
}

// QualifiedNames.__sql__
pub fn qualified_names<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let inner = node.getattr(intern!(py, "node"))?;
    // peewee 4: the scope is a constructor argument (SCOPE_COLUMN by default,
    // SCOPE_NORMAL from `qualify_names()`).
    let scope: u8 = node.getattr(intern!(py, "_scope"))?.extract()?;
    ctx.with(Over::default().scope(scope), |ctx| ctx.sql(&inner))
}

// NamespaceAttribute.__sql__
pub fn namespace_attribute<'py>(ctx: &mut Ctx<'py>, node: &Bound<'py, PyAny>) -> PyResult<()> {
    let py = ctx.py;
    let ns: String = node
        .getattr(intern!(py, "_namespace"))?
        .getattr(intern!(py, "_name"))?
        .extract()?;
    let attr: String = node.getattr(intern!(py, "_attribute"))?.extract()?;
    ctx.literal(&format!("{}.", ns));
    ctx.entity(&[&attr])
}
