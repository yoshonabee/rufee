//! rufee: peewee's SQL rendering `Context`, implemented in Rust.
//!
//! The Python side (`python/rufee/_context.py`) subclasses `peewee.Context`
//! and hands top-level query nodes to [`render`]. Anything this crate does not
//! understand raises [`Unsupported`], and the Python side falls back to
//! peewee's own renderer.

use std::cell::RefCell;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::rc::Rc;

use pyo3::create_exception;
use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

pub mod classes;
pub mod convert;
pub mod ctx;
pub mod nodes;

create_exception!(
    _native,
    Unsupported,
    PyException,
    "The Rust renderer does not support this node; fall back to peewee."
);

/// Render a top-level peewee query node.
///
/// * `query`       – a `peewee.BaseQuery` instance
/// * `scope`       – peewee `SCOPE_*` constant of the initial state
/// * `parentheses` – initial `State.parentheses`
/// * `settings`    – the `Context(**settings)` keyword arguments
///
/// Returns `(sql, params)` exactly as `peewee.Context.query()` would.
#[pyfunction]
fn render<'py>(
    py: Python<'py>,
    query: &Bound<'py, PyAny>,
    scope: u8,
    parentheses: bool,
    settings: &Bound<'py, PyDict>,
) -> PyResult<(String, Vec<Py<PyAny>>)> {
    let consumed: ctx::Consumed = Rc::new(RefCell::new(Vec::new()));
    let result = catch_unwind(AssertUnwindSafe(
        || -> PyResult<(String, Vec<Py<PyAny>>)> {
            let mut c = ctx::Ctx::new(py, scope, parentheses, settings, Rc::clone(&consumed))?;
            c.sql(query)?;
            Ok(c.finish())
        },
    ));

    let result = match result {
        Ok(r) => r,
        Err(panic) => {
            let msg = panic
                .downcast_ref::<&str>()
                .map(|s| s.to_string())
                .or_else(|| panic.downcast_ref::<String>().cloned())
                .unwrap_or_else(|| "unknown panic".to_string());
            Err(Unsupported::new_err(format!(
                "rust renderer panicked: {msg}"
            )))
        }
    };
    result.map_err(|err| attach_consumed(py, err, &consumed))
}

/// Attribute of a render error listing the one-shot iterators Rust read.
///
/// peewee's fallback render runs on the same query, so it would find those
/// iterators consumed. The Python side replays these items to it.
const CONSUMED_ATTR: &str = "_rufee_consumed";

fn attach_consumed(py: Python<'_>, err: PyErr, consumed: &ctx::Consumed) -> PyErr {
    let consumed = consumed.borrow();
    if consumed.is_empty() {
        return err;
    }
    let pairs: Vec<(Py<PyAny>, Py<PyAny>)> = consumed
        .iter()
        .map(|(it, items)| (it.clone_ref(py), items.clone_ref(py)))
        .collect();
    // An exception that refuses attributes keeps its type and message; the
    // fallback then sees the consumed iterators, as before this existed.
    if let Ok(list) = PyList::new(py, pairs) {
        let _ = err.value(py).setattr(CONSUMED_ATTR, list);
    }
    err
}

#[pymodule]
fn _native(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("Unsupported", py.get_type::<Unsupported>())?;
    m.add_function(wrap_pyfunction!(render, m)?)?;
    m.add("CONSUMED_ATTR", CONSUMED_ATTR)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
