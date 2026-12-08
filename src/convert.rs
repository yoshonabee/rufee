//! `field.db_value(value)` without a call into Python, where peewee's own
//! implementation would return the value unchanged.
//!
//! A bulk insert converts every cell through its column's `db_value`, usually
//! a stock field whose `db_value` / `adapt` hands the value straight back (a
//! `str` into a `CharField`, an `int` into an `IntegerField`, `None` into any
//! of them). The answer for such a column is worked out once per render from
//! the field's class and instance dict, then applied per cell. Anything else,
//! including a subclass that overrides either method, a field that overrides
//! one on the instance, and any value of another type, goes through the
//! Python call as before. The value returned is the very object peewee would
//! return, so the parameters are identical.

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyString};

use crate::classes::{isa, Classes};

/// What `type(field).adapt` is, among the implementations that return some
/// values unchanged.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Adapt {
    /// `Field.adapt`: `return value`.
    Identity,
    /// `_StringField.adapt` (`CharField`, `TextField`): a `str` is returned as is.
    Str,
    /// `IntegerField.adapt` (`AutoField`, `BigIntegerField`, ...): `int(value)`,
    /// the same object for an exact `int`.
    Int,
    /// `FloatField.adapt` (`DoubleField`): `float(value)`, the same object for
    /// an exact `float`.
    Float,
    /// `BooleanField.adapt = bool`: the same object for a `bool`.
    Bool,
    /// `DateTimeField.adapt`: anything but a non-empty `str` is returned as is;
    /// only an exact `datetime` is taken here.
    DateTime,
    /// Some other `adapt`: only `None` is answered (`Field.db_value` returns
    /// it without calling `adapt`).
    Other,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Plan {
    /// Call `field.db_value` in Python.
    Python,
    /// `Field.db_value`: `value if value is None else self.adapt(value)`.
    Base(Adapt),
    /// `ForeignKeyField.db_value`: unwrap a related model instance, then
    /// `self.rel_field.db_value(value)`. The chain of `rel_field`s is followed
    /// when the plan is made; this is the `adapt` of the field it ends at.
    ForeignKey(Adapt),
}

/// How deep a chain of foreign keys to foreign keys is followed.
const MAX_DEPTH: usize = 4;

/// Whether `type(field).db_value` is one of peewee's own two functions,
/// `Field.db_value` or `ForeignKeyField.db_value`. Reading `field.db_value`
/// then only builds a bound method (or returns an instance attribute), which
/// has no effect of its own, so it can wait until a value needs it.
pub fn stock_db_value(field: &Bound<'_, PyAny>, c: &Classes) -> PyResult<bool> {
    let py = field.py();
    let db_value = field.get_type().getattr(intern!(py, "db_value"))?;
    Ok(db_value.is(c.field_db_value.bind(py)) || db_value.is(c.foreign_key_db_value.bind(py)))
}

/// The plan for `field.db_value`.
pub fn plan(field: &Bound<'_, PyAny>, c: &Classes) -> PyResult<Plan> {
    plan_at(field, c, 0)
}

fn plan_at(field: &Bound<'_, PyAny>, c: &Classes, depth: usize) -> PyResult<Plan> {
    let py = field.py();
    if depth > MAX_DEPTH || !isa(field, &c.field)? || overridden_on_instance(field)? {
        return Ok(Plan::Python);
    }
    let tp = field.get_type();
    let db_value = tp.getattr(intern!(py, "db_value"))?;
    if db_value.is(c.field_db_value.bind(py)) {
        let adapt = tp.getattr(intern!(py, "adapt"))?;
        let kind = if adapt.is(c.field_adapt.bind(py)) {
            Adapt::Identity
        } else if adapt.is(c.string_adapt.bind(py)) {
            Adapt::Str
        } else if adapt.is(c.integer_adapt.bind(py)) {
            Adapt::Int
        } else if adapt.is(c.float_adapt.bind(py)) {
            Adapt::Float
        } else if adapt.is(c.builtin_bool.bind(py)) {
            Adapt::Bool
        } else if adapt.is(c.datetime_adapt.bind(py)) {
            Adapt::DateTime
        } else {
            Adapt::Other
        };
        return Ok(Plan::Base(kind));
    }
    if db_value.is(c.foreign_key_db_value.bind(py)) {
        let rel_field = field.getattr(intern!(py, "rel_field"))?;
        return Ok(match plan_at(&rel_field, c, depth + 1)? {
            Plan::Base(adapt) | Plan::ForeignKey(adapt) => Plan::ForeignKey(adapt),
            Plan::Python => Plan::Python,
        });
    }
    Ok(Plan::Python)
}

/// Whether `db_value` or `adapt` is set on the field instance itself.
fn overridden_on_instance(field: &Bound<'_, PyAny>) -> PyResult<bool> {
    let py = field.py();
    let Ok(attrs) = field.getattr(intern!(py, "__dict__")) else {
        return Ok(true);
    };
    let Ok(attrs) = attrs.cast_into::<PyDict>() else {
        return Ok(true);
    };
    Ok(attrs.contains(intern!(py, "db_value"))? || attrs.contains(intern!(py, "adapt"))?)
}

/// `field.db_value(value)` when the plan answers it without Python, else
/// `None` and the caller makes the call.
#[inline]
pub fn apply<'py>(plan: Plan, value: &Bound<'py, PyAny>, c: &Classes) -> Option<Bound<'py, PyAny>> {
    let adapt = match plan {
        Plan::Python => return None,
        Plan::Base(adapt) => adapt,
        // `isinstance(value, self.rel_model)` is false for a value of a
        // builtin type, at every field of the chain, so the value reaches the
        // last `rel_field.db_value` unchanged.
        Plan::ForeignKey(adapt) => {
            if !is_builtin_scalar(value, c) {
                return None;
            }
            adapt
        }
    };
    if value.is_none() {
        return Some(value.clone());
    }
    let same = match adapt {
        Adapt::Identity => true,
        Adapt::Str => value.is_exact_instance_of::<PyString>(),
        // `is_exact_instance_of::<PyInt>` excludes `bool`: `int(True)` is 1.
        Adapt::Int => value.is_exact_instance_of::<PyInt>(),
        Adapt::Float => value.is_exact_instance_of::<PyFloat>(),
        Adapt::Bool => value.is_exact_instance_of::<PyBool>(),
        Adapt::DateTime => value.get_type().is(c.datetime.bind(value.py())),
        Adapt::Other => false,
    };
    same.then(|| value.clone())
}

fn is_builtin_scalar(value: &Bound<'_, PyAny>, c: &Classes) -> bool {
    value.is_none()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyFloat>()
        || value.is_exact_instance_of::<PyBool>()
        || value.get_type().is(c.datetime.bind(value.py()))
}
