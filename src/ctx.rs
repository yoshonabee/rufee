//! A Rust mirror of `peewee.Context` / `State` / `AliasManager`.
//!
//! Semantics follow peewee 3.17.x exactly: scope and settings are inherited on
//! `with ctx(...)`, `parentheses` is not; entering a state with `parentheses`
//! writes `(` and leaving it writes `)`.

use pyo3::intern;
use std::cell::RefCell;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyIterator, PyList, PyString, PyTuple};

use crate::classes::{
    classes, is_plain_scalar, isa, meta_table, Classes, SmallPtrMap, SCOPE_COLUMN, SCOPE_NORMAL,
};
use crate::convert;
use crate::nodes;
use crate::Unsupported;

/// The dialect part of `State.settings`: everything `get_context_options()`
/// produces. Fixed for the whole render, so it lives on the `Ctx`, not on the
/// per-scope state, and is never cloned.
pub struct Dialect {
    pub param: Option<String>,
    /// `quote` as (open, close) characters; peewee default `""`.
    pub quote: (char, char),
    pub operations: Option<Py<PyDict>>,
    pub nulls_ordering: bool,
    pub limit_max: Option<Py<PyAny>>,
    pub for_update: bool,
    /// peewee 4.5: render `a || b` as `CONCAT(a, b)` (MySQL).
    pub use_concat_function: bool,
    pub compound_select_parentheses: Option<i64>,
    pub conflict_statement: Option<Py<PyAny>>,
    pub conflict_update: Option<Py<PyAny>>,
    /// The original kwargs dict, so a peewee `Context` with identical settings
    /// can be constructed when a Python hook has to be called with a context.
    pub raw: Py<PyDict>,
}

/// The per-scope part of `State.settings`: the flags nodes set with
/// `with ctx(...)`. Cloned on every scope change, so it is kept tiny.
#[derive(Clone, Default)]
pub struct Flags {
    pub converter: Conv,
    pub in_expr: bool,
    pub in_function: bool,
    /// peewee 4: set by `Function` for a lone sub-select argument of a
    /// `subquery_functions` member (EXISTS, ANY, ...), whose own parentheses
    /// are then dropped.
    pub bare_subquery: bool,
    /// peewee 4: set while rendering a SELECT list, which is SCOPE_SOURCE
    /// but holds operands, not FROM/JOIN sources.
    pub in_projection: bool,
    pub subquery: bool,
    pub is_fk_expr: bool,
    pub value_literals: bool,
}

/// `State.converter`: what `ctx.value()` applies to a value that comes with no
/// converter of its own.
#[derive(Clone, Default)]
pub enum Conv {
    /// `None` or `False`: the value is used as it is.
    #[default]
    None,
    Callable(Py<PyAny>),
    /// `field.db_value` of a field whose class uses one of peewee's own
    /// `db_value` functions (see `convert::stock_db_value`). The bound method
    /// is only built when a value needs the call; `plan` is worked out for
    /// the first value converted and answers the values peewee would return
    /// unchanged.
    Field {
        field: Py<PyAny>,
        plan: Option<convert::Plan>,
    },
}

impl Conv {
    /// The converter as the Python callable peewee holds, `None` when unset.
    pub fn callable<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        match self {
            Conv::None => Ok(None),
            Conv::Callable(f) => Ok(Some(f.bind(py).clone())),
            Conv::Field { field, .. } => Ok(Some(field.bind(py).getattr(intern!(py, "db_value"))?)),
        }
    }
}

/// The settings the renderer reads, in the order of `Settings::values`.
const SETTING_NAMES: [&str; SETTINGS] = [
    "param",
    "quote",
    "operations",
    "nulls_ordering",
    "limit_max",
    "for_update",
    "use_concat_function",
    "compound_select_parentheses",
    "conflict_statement",
    "conflict_update",
    "converter",
    "in_expr",
    "in_function",
    "bare_subquery",
    "in_projection",
    "subquery",
    "is_fk_expr",
    "value_literals",
];
const SETTINGS: usize = 18;
const PARAM: usize = 0;
const QUOTE: usize = 1;
const OPERATIONS: usize = 2;
const NULLS_ORDERING: usize = 3;
const LIMIT_MAX: usize = 4;
const FOR_UPDATE: usize = 5;
const USE_CONCAT_FUNCTION: usize = 6;
const COMPOUND_SELECT_PARENTHESES: usize = 7;
const CONFLICT_STATEMENT: usize = 8;
const CONFLICT_UPDATE: usize = 9;
const CONVERTER: usize = 10;
const IN_EXPR: usize = 11;
const IN_FUNCTION: usize = 12;
const BARE_SUBQUERY: usize = 13;
const IN_PROJECTION: usize = 14;
const SUBQUERY: usize = 15;
const IS_FK_EXPR: usize = 16;
const VALUE_LITERALS: usize = 17;

/// The key objects of a settings dict seen before, in dict order, each with
/// the setting it names (or none: `field_types`, `index_schema_prefix`, ...).
///
/// `Context(**settings)` builds a new dict per render, but from the same
/// code, so with the same interned key objects in the same order. Such a
/// dict is read in one pass, comparing a pointer per key, instead of one
/// lookup per setting. Holding the keys keeps their addresses from being
/// reused; a key is an exact `str`, so the same object is the same key.
struct Layout {
    keys: Vec<(Py<PyAny>, Option<u8>)>,
}

/// Layouts kept per thread: one per dialect in use, in practice.
const LAYOUTS: usize = 4;

thread_local! {
    static SETTING_LAYOUTS: RefCell<Vec<Layout>> = const { RefCell::new(Vec::new()) };
}

/// The values of the settings the renderer reads; `None` for a missing key.
struct Settings<'py> {
    values: [Option<Bound<'py, PyAny>>; SETTINGS],
}

impl<'py> Settings<'py> {
    fn read(d: &Bound<'py, PyDict>) -> PyResult<Self> {
        let mut values: [Option<Bound<'py, PyAny>>; SETTINGS] = Default::default();
        let known = SETTING_LAYOUTS.with(|layouts| {
            let layouts = layouts.borrow();
            'layout: for layout in layouts.iter() {
                if layout.keys.len() != d.len() {
                    continue;
                }
                for ((k, v), (seen, slot)) in d.iter().zip(&layout.keys) {
                    if !k.is(seen) {
                        values = Default::default();
                        continue 'layout;
                    }
                    if let Some(slot) = slot {
                        values[*slot as usize] = Some(v);
                    }
                }
                return true;
            }
            false
        });
        if known {
            return Ok(Settings { values });
        }
        // A new layout: name each key by its content. A key that is not an
        // exact `str` could equal a setting name in its own way, so such a
        // dict is read with one lookup per setting and not remembered.
        let mut keys = Vec::with_capacity(d.len());
        let mut plain = true;
        for (k, v) in d.iter() {
            if !k.is_exact_instance_of::<PyString>() {
                plain = false;
                break;
            }
            let name: &str = k.extract()?;
            let slot = SETTING_NAMES.iter().position(|n| *n == name);
            if let Some(slot) = slot {
                values[slot] = Some(v);
            }
            keys.push((k.unbind(), slot.map(|s| s as u8)));
        }
        if !plain {
            for (slot, name) in SETTING_NAMES.iter().enumerate() {
                values[slot] = d.get_item(name)?;
            }
            return Ok(Settings { values });
        }
        SETTING_LAYOUTS.with(|layouts| {
            let mut layouts = layouts.borrow_mut();
            if layouts.len() == LAYOUTS {
                layouts.remove(0);
            }
            layouts.push(Layout { keys });
        });
        Ok(Settings { values })
    }

    /// `settings.get(name)` when truthy.
    fn obj(&self, slot: usize) -> PyResult<Option<Py<PyAny>>> {
        match &self.values[slot] {
            Some(v) if v.is_truthy()? => Ok(Some(v.clone().unbind())),
            _ => Ok(None),
        }
    }

    fn bool(&self, slot: usize) -> PyResult<bool> {
        match &self.values[slot] {
            Some(v) => v.is_truthy(),
            None => Ok(false),
        }
    }

    fn str(&self, slot: usize) -> PyResult<Option<String>> {
        match &self.values[slot] {
            Some(v) if !v.is_none() => Ok(Some(v.extract()?)),
            _ => Ok(None),
        }
    }
}

impl Dialect {
    fn from_settings(s: &Settings<'_>, d: &Bound<'_, PyDict>) -> PyResult<Self> {
        let compound_select_parentheses = match &s.values[COMPOUND_SELECT_PARENTHESES] {
            Some(v) if !v.is_none() => Some(v.extract::<i64>()?),
            _ => None,
        };
        let quote = match s.str(QUOTE)? {
            Some(q) => {
                let mut it = q.chars();
                (it.next().unwrap_or('"'), it.next().unwrap_or('"'))
            }
            None => ('"', '"'),
        };
        let operations = match &s.values[OPERATIONS] {
            Some(v) if v.is_truthy()? => Some(v.clone().cast_into::<PyDict>()?.unbind()),
            _ => None,
        };
        Ok(Dialect {
            param: s.str(PARAM)?,
            quote,
            operations,
            nulls_ordering: s.bool(NULLS_ORDERING)?,
            limit_max: s.obj(LIMIT_MAX)?,
            for_update: s.bool(FOR_UPDATE)?,
            use_concat_function: s.bool(USE_CONCAT_FUNCTION)?,
            compound_select_parentheses,
            conflict_statement: s.obj(CONFLICT_STATEMENT)?,
            conflict_update: s.obj(CONFLICT_UPDATE)?,
            // Not copied: nothing writes to the settings dict during a render,
            // and every user of `raw` copies it before changing anything.
            raw: d.clone().unbind(),
        })
    }

    /// The same dialect, for `as_new()`, without parsing the settings again.
    fn clone_ref(&self, py: Python<'_>) -> Self {
        let opt = |o: &Option<Py<PyAny>>| o.as_ref().map(|v| v.clone_ref(py));
        Dialect {
            param: self.param.clone(),
            quote: self.quote,
            operations: self.operations.as_ref().map(|v| v.clone_ref(py)),
            nulls_ordering: self.nulls_ordering,
            limit_max: opt(&self.limit_max),
            for_update: self.for_update,
            use_concat_function: self.use_concat_function,
            compound_select_parentheses: self.compound_select_parentheses,
            conflict_statement: opt(&self.conflict_statement),
            conflict_update: opt(&self.conflict_update),
            raw: self.raw.clone_ref(py),
        }
    }
}

impl Flags {
    fn from_settings(s: &Settings<'_>) -> PyResult<Self> {
        Ok(Flags {
            converter: match s.obj(CONVERTER)? {
                Some(f) => Conv::Callable(f),
                None => Conv::None,
            },
            in_expr: s.bool(IN_EXPR)?,
            in_function: s.bool(IN_FUNCTION)?,
            bare_subquery: s.bool(BARE_SUBQUERY)?,
            in_projection: s.bool(IN_PROJECTION)?,
            subquery: s.bool(SUBQUERY)?,
            is_fk_expr: s.bool(IS_FK_EXPR)?,
            value_literals: s.bool(VALUE_LITERALS)?,
        })
    }
}

#[derive(Clone)]
pub struct State {
    pub scope: u8,
    pub parentheses: bool,
    pub flags: Flags,
}

/// A converter argument as peewee's `ctx.value()` sees it:
/// `None` → use the state's converter, `False` → no conversion, callable → use it.
pub enum Converter<'a, 'py> {
    Default,
    NoConvert,
    Fn(&'a Bound<'py, PyAny>),
}

/// The overrides accepted by `ctx(**overrides)`. Only the keys the renderer
/// ever passes are modelled.
#[derive(Default)]
pub struct Over {
    pub scope: Option<u8>,
    pub parentheses: Option<bool>,
    pub converter: Option<Conv>,
    pub in_expr: Option<bool>,
    pub in_function: Option<bool>,
    pub bare_subquery: Option<bool>,
    pub in_projection: Option<bool>,
    pub subquery: Option<bool>,
    pub is_fk_expr: Option<bool>,
    pub value_literals: Option<bool>,
}

impl Over {
    pub fn scope(mut self, s: u8) -> Self {
        self.scope = Some(s);
        self
    }
    pub fn parens(mut self, p: bool) -> Self {
        self.parentheses = Some(p);
        self
    }
    pub fn converter(mut self, c: Conv) -> Self {
        self.converter = Some(c);
        self
    }
    pub fn in_expr(mut self, v: bool) -> Self {
        self.in_expr = Some(v);
        self
    }
    pub fn in_function(mut self, v: bool) -> Self {
        self.in_function = Some(v);
        self
    }
    pub fn bare_subquery(mut self, v: bool) -> Self {
        self.bare_subquery = Some(v);
        self
    }
    pub fn in_projection(mut self, v: bool) -> Self {
        self.in_projection = Some(v);
        self
    }
    pub fn subquery(mut self, v: bool) -> Self {
        self.subquery = Some(v);
        self
    }
    pub fn is_fk_expr(mut self, v: bool) -> Self {
        self.is_fk_expr = Some(v);
        self
    }
    pub fn value_literals(mut self, v: bool) -> Self {
        self.value_literals = Some(v);
        self
    }
}

/// peewee's `AliasManager`: a stack of `{source: alias}` dicts keyed with
/// Python hashing (sources define `__hash__`/`__eq__`), one counter.
pub struct AliasManager<'py> {
    /// The first level, which every query has.
    first: AliasLevel<'py>,
    /// The levels above it (CTEs, the right side of a compound select).
    deeper: Vec<AliasLevel<'py>>,
    current: usize, // 1-based like peewee's `_current_index`
    counter: usize,
}

struct AliasLevel<'py> {
    /// Source of truth: peewee semantics, keyed with Python hash/eq.
    mapping: Bound<'py, PyDict>,
    /// Identity fast path: object address -> alias. Sources are looked up
    /// many times per query (every column reference) and each dict lookup
    /// costs a Python-level `__hash__` call; the same object always maps to
    /// the same alias within a level. `mapping` holds every object entered
    /// here, so an address cannot be reused while it is listed.
    by_id: SmallPtrMap<AliasEntry<'py>>,
}

impl<'py> AliasLevel<'py> {
    fn new(py: Python<'py>) -> Self {
        AliasLevel {
            mapping: PyDict::new(py),
            by_id: SmallPtrMap::default(),
        }
    }
}

#[derive(Clone)]
pub struct AliasEntry<'py> {
    /// The alias, a `str`: the object stored in the level's dict.
    alias: Bound<'py, PyAny>,
    /// The source's own `_alias` has been applied at this level (see
    /// `AliasManager::settled`).
    settled: bool,
}

/// `'t%d' % counter` as a Python `str`.
fn counter_alias(py: Python<'_>, counter: usize) -> Bound<'_, PyAny> {
    let mut buf = [0u8; 24];
    let mut at = buf.len();
    let mut n = counter;
    loop {
        at -= 1;
        buf[at] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    at -= 1;
    buf[at] = b't';
    let text = std::str::from_utf8(&buf[at..]).expect("ascii digits");
    PyString::new(py, text).into_any()
}

impl<'py> AliasManager<'py> {
    fn new(py: Python<'py>) -> Self {
        AliasManager {
            first: AliasLevel::new(py),
            deeper: Vec::new(),
            current: 1,
            counter: 0,
        }
    }

    #[inline]
    fn level(&self) -> &AliasLevel<'py> {
        match self.current {
            1 => &self.first,
            n => &self.deeper[n - 2],
        }
    }

    #[inline]
    fn level_mut(&mut self) -> &mut AliasLevel<'py> {
        match self.current {
            1 => &mut self.first,
            n => &mut self.deeper[n - 2],
        }
    }

    /// `alias_manager.add(source)` / `alias_manager[source]`: the alias, a `str`.
    pub fn get(&mut self, source: &Bound<'py, PyAny>) -> PyResult<&Bound<'py, PyAny>> {
        let key = source.as_ptr() as usize;
        if self.level().by_id.get(key).is_none() {
            let m = self.level().mapping.clone();
            // An empty level holds no equal source: `set_item` below hashes
            // the source (and raises for an unhashable one) as the lookup would.
            let found = if m.is_empty() {
                None
            } else {
                m.get_item(source)?
            };
            let alias = match found {
                Some(alias) => {
                    alias.extract::<&str>()?;
                    alias
                }
                None => {
                    // `self._counter += 1` comes first in peewee too.
                    self.counter += 1;
                    let alias = counter_alias(source.py(), self.counter);
                    self.level().mapping.set_item(source, &alias)?;
                    alias
                }
            };
            self.level_mut().by_id.insert(
                key,
                AliasEntry {
                    alias,
                    settled: false,
                },
            );
        }
        Ok(&self
            .level()
            .by_id
            .get(key)
            .expect("alias entered above")
            .alias)
    }

    /// Whether `source` went through `if self._alias: mapping[self] =
    /// self._alias` at this level and still has the alias it got then. A
    /// table is referenced once per column of the query; its `_alias` does
    /// not change during a render, so it is read for the first reference only.
    #[inline]
    pub fn settled(&self, source: &Bound<'py, PyAny>) -> bool {
        self.level()
            .by_id
            .get(source.as_ptr() as usize)
            .is_some_and(|e| e.settled)
    }

    /// Record that `source`'s own `_alias` is applied; call after `get`.
    #[inline]
    pub fn settle(&mut self, source: &Bound<'py, PyAny>) {
        if let Some(e) = self.level_mut().by_id.get_mut(source.as_ptr() as usize) {
            e.settled = true;
        }
    }

    /// `alias_manager[source] = alias`. `alias` is a `str`.
    pub fn set(&mut self, source: &Bound<'py, PyAny>, alias: &Bound<'py, PyAny>) -> PyResult<()> {
        let key = source.as_ptr() as usize;
        let text: &str = alias.extract()?;
        let level = self.level_mut();
        // The same object already carries this alias at this level: storing
        // it again changes nothing.
        if let Some(e) = level.by_id.get(key) {
            if e.alias.is(alias) || e.alias.extract::<&str>()? == text {
                return Ok(());
            }
        }
        // If an *equal* (not identical) source already had a different alias,
        // other objects' identity entries could now be stale; drop them.
        if !level.mapping.is_empty() {
            if let Some(prev) = level.mapping.get_item(source)? {
                if prev.extract::<&str>()? != text {
                    level.by_id.clear();
                }
            }
        }
        level.mapping.set_item(source, alias)?;
        level.by_id.insert(
            key,
            AliasEntry {
                alias: alias.clone(),
                settled: false,
            },
        );
        Ok(())
    }

    pub fn push(&mut self, py: Python<'py>) {
        self.current += 1;
        if self.current - 1 > self.deeper.len() {
            self.deeper.push(AliasLevel::new(py));
        }
        // A reused level is empty: peewee 4's pop() clears it.
    }

    pub fn pop(&mut self) -> PyResult<()> {
        if self.current == 1 {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "Cannot pop() from empty alias manager.",
            ));
        }
        // peewee 4 clears the level being left, so a later push() at the same
        // depth starts empty (e.g. a second CTE numbers its sources afresh
        // from the shared counter instead of reusing the first CTE's).
        let level = self.level_mut();
        level.mapping.clear();
        level.by_id.clear();
        self.current -= 1;
        Ok(())
    }

    /// `dict(alias_manager.mapping)`: a copy of the current level.
    pub fn snapshot(&self) -> PyResult<AliasSnapshot<'py>> {
        let level = self.level();
        Ok(AliasSnapshot(level.mapping.copy()?, level.by_id.clone()))
    }

    /// `alias_manager.mapping.update(snapshot)`.
    pub fn seed(&mut self, snap: &AliasSnapshot<'py>) -> PyResult<()> {
        let level = self.level_mut();
        level.mapping.update(snap.0.as_mapping())?;
        for (k, v) in snap.1.iter() {
            level.by_id.insert(k, v.clone());
        }
        Ok(())
    }
}

/// A copy of one alias level: the dict and its identity entries.
pub struct AliasSnapshot<'py>(Bound<'py, PyDict>, SmallPtrMap<AliasEntry<'py>>);

pub struct Ctx<'py> {
    pub py: Python<'py>,
    pub c: &'static Classes,
    pub sql: String,
    pub values: Vec<Py<PyAny>>,
    pub dialect: Dialect,
    pub state: State,
    pub aliases: AliasManager<'py>,
    /// `model._meta.table` per model class, read once per render: every
    /// column of the query asks for its model's table. Metadata is not
    /// expected to change while a query renders.
    tables: SmallPtrMap<(Bound<'py, PyAny>, Bound<'py, PyAny>)>,
    /// The kinds of the node types met in this render (see `nodes::kind_of`).
    pub kinds: nodes::KindCache,
}

/// `(iterator, tuple of the items read from it)`, in reading order.
pub type Consumed = Vec<(Py<PyAny>, Py<PyAny>)>;

thread_local! {
    /// One-shot iterators read by the render running on this thread, with
    /// the items read from each. The scratch contexts of `as_new` read the
    /// same query and record here too. If the render fails, the Python side
    /// gives these items back to peewee's fallback render (see `lib.rs`).
    static CONSUMED: RefCell<Consumed> = const { RefCell::new(Vec::new()) };
}

/// Start recording for a new render: returns the list of the render this one
/// interrupts (a converter may render another query), to hand back to
/// `end_consumed`.
pub fn begin_consumed() -> Consumed {
    CONSUMED.take()
}

/// Stop recording: puts `outer` back and returns what this render read.
pub fn end_consumed(outer: Consumed) -> Consumed {
    CONSUMED.replace(outer)
}

impl<'py> Ctx<'py> {
    pub fn new(
        py: Python<'py>,
        scope: u8,
        parentheses: bool,
        settings: &Bound<'py, PyDict>,
    ) -> PyResult<Self> {
        let read = Settings::read(settings)?;
        Ok(Ctx {
            py,
            c: classes(py)?,
            sql: String::with_capacity(256),
            values: Vec::new(),
            dialect: Dialect::from_settings(&read, settings)?,
            state: State {
                scope,
                parentheses,
                flags: Flags::from_settings(&read)?,
            },

            aliases: AliasManager::new(py),
            tables: SmallPtrMap::default(),
            kinds: nodes::KindCache::default(),
        })
    }

    /// `Context.as_new()`: same settings, fresh everything else. peewee passes
    /// the *current* settings dict, so the flags carry over too.
    pub fn as_new(&self) -> PyResult<Ctx<'py>> {
        Ok(Ctx {
            py: self.py,
            c: self.c,
            sql: String::with_capacity(64),
            values: Vec::new(),
            dialect: self.dialect.clone_ref(self.py),
            state: State {
                scope: SCOPE_NORMAL,
                parentheses: false,
                flags: self.state.flags.clone(),
            },

            aliases: AliasManager::new(self.py),

            tables: SmallPtrMap::default(),
            kinds: nodes::KindCache::default(),
        })
    }

    /// `for item in obj` over input the caller put in the query: any
    /// iterable. A one-shot iterator is read whole and recorded in
    /// for this render, so that a failed render can give its items back to peewee.
    pub fn iter_input(&self, obj: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyAny>>> {
        if let Ok(list) = obj.cast_exact::<PyList>() {
            return Ok(list.iter().collect());
        }
        if let Ok(tuple) = obj.cast_exact::<PyTuple>() {
            return Ok(tuple.iter().collect());
        }
        if !obj.is_instance_of::<PyIterator>() {
            return obj.try_iter()?.collect();
        }
        let mut items = Vec::new();
        let mut error = None;
        for item in obj.try_iter()? {
            match item {
                Ok(v) => items.push(v),
                Err(e) => {
                    error = Some(e);
                    break;
                }
            }
        }
        let read = PyTuple::new(self.py, &items)?.into_any().unbind();
        CONSUMED.with(|c| c.borrow_mut().push((obj.clone().unbind(), read)));
        match error {
            Some(e) => Err(e),
            None => Ok(items),
        }
    }

    /// The items of `NodeList(obj)`: `len(obj)`, then `obj[i]`. Like
    /// peewee, this refuses what has no length (a generator, `map`) and
    /// what cannot be indexed (a set), and never consumes an iterator.
    pub fn seq_input(&self, obj: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyAny>>> {
        if let Ok(list) = obj.cast::<PyList>() {
            return Ok(list.iter().collect());
        }
        if let Ok(tuple) = obj.cast::<PyTuple>() {
            return Ok(tuple.iter().collect());
        }
        let n = obj.len()?;
        (0..n).map(|i| obj.get_item(i)).collect()
    }

    /// `model._meta.table` for a model class.
    pub fn model_table(&mut self, model: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let key = model.as_ptr() as usize;
        if let Some((_, table)) = self.tables.get(key) {
            return Ok(table.clone());
        }
        let table = meta_table(&model.getattr(intern!(self.py, "_meta"))?, self.c)?;
        // Holding the model keeps `key` from being reused.
        self.tables.insert(key, (model.clone(), table.clone()));
        Ok(table)
    }

    #[inline]
    pub fn scope(&self) -> u8 {
        self.state.scope
    }

    #[inline]
    pub fn literal(&mut self, s: &str) -> &mut Self {
        self.sql.push_str(s);
        self
    }

    /// `with ctx(**over): body(ctx)` — push, `(`, body, `)`, pop.
    pub fn with<F>(&mut self, over: Over, body: F) -> PyResult<()>
    where
        F: FnOnce(&mut Ctx<'py>) -> PyResult<()>,
    {
        let mut st = State {
            scope: over.scope.unwrap_or(self.state.scope),
            parentheses: over.parentheses.unwrap_or(false),
            flags: self.state.flags.clone(),
        };
        if let Some(v) = over.converter {
            st.flags.converter = v;
        }
        if let Some(v) = over.in_expr {
            st.flags.in_expr = v;
        }
        if let Some(v) = over.in_function {
            st.flags.in_function = v;
        }
        if let Some(v) = over.bare_subquery {
            st.flags.bare_subquery = v;
        }
        if let Some(v) = over.in_projection {
            st.flags.in_projection = v;
        }
        if let Some(v) = over.subquery {
            st.flags.subquery = v;
        }
        if let Some(v) = over.is_fk_expr {
            st.flags.is_fk_expr = v;
        }
        if let Some(v) = over.value_literals {
            st.flags.value_literals = v;
        }
        // The state to return to stays here, on the Rust stack.
        let prev = std::mem::replace(&mut self.state, st);
        if self.state.parentheses {
            self.sql.push('(');
        }
        let r = body(self);
        // __exit__ runs even when the body raised.
        if self.state.parentheses {
            self.sql.push(')');
        }
        self.state = prev;
        r
    }

    /// `with ctx.push_alias(): body(ctx)`.
    pub fn with_alias_scope<F>(&mut self, body: F) -> PyResult<()>
    where
        F: FnOnce(&mut Ctx<'py>) -> PyResult<()>,
    {
        self.aliases.push(self.py);
        let r = body(self);
        self.aliases.pop()?;
        r
    }

    /// `ctx.sql(obj)`.
    pub fn sql(&mut self, obj: &Bound<'py, PyAny>) -> PyResult<()> {
        nodes::render(self, obj)
    }

    /// `ctx.sql(Entity(*path))` without building the Python node.
    pub fn entity(&mut self, path: &[&str]) -> PyResult<()> {
        let mut first = true;
        for part in path.iter().filter(|p| !p.is_empty()) {
            if !first {
                self.sql.push('.');
            }
            first = false;
            self.quoted_part(part);
        }
        Ok(())
    }

    /// One quoted `Entity` path part. `Entity.__sql__` escapes the opening
    /// quote character by replacing it with both quote characters
    /// (`p.replace(q, quote_chars)`), then wraps the part in them.
    #[inline]
    pub fn quoted_part(&mut self, part: &str) {
        push_quoted(&mut self.sql, self.dialect.quote, part);
    }

    /// `ctx.sql(Entity(ctx.alias_manager[source]))`.
    pub fn alias_entity(&mut self, source: &Bound<'py, PyAny>) -> PyResult<()> {
        let alias = self.aliases.get(source)?;
        push_quoted(&mut self.sql, self.dialect.quote, alias.extract()?);
        Ok(())
    }

    /// `ctx.sql(Entity(*path))` for a `_path` attribute: a tuple of strings
    /// (any iterable of them is accepted), empty parts dropped.
    pub fn entity_path(&mut self, path: &Bound<'py, PyAny>) -> PyResult<()> {
        let mut first = true;
        let mut part = |ctx: &mut Self, p: &Bound<'py, PyAny>| -> PyResult<()> {
            let p: &str = p.extract()?;
            if !p.is_empty() {
                if !first {
                    ctx.sql.push('.');
                }
                first = false;
                ctx.quoted_part(p);
            }
            Ok(())
        };
        if let Ok(tuple) = path.cast_exact::<PyTuple>() {
            for p in tuple.iter() {
                part(self, &p)?;
            }
        } else {
            for p in path.try_iter()? {
                part(self, &p?)?;
            }
        }
        Ok(())
    }

    /// Write the parameter placeholder (`ctx.state.param or '?'`).
    #[inline]
    pub fn placeholder(&mut self) {
        match &self.dialect.param {
            Some(p) => self.sql.push_str(p),
            None => self.sql.push('?'),
        }
    }

    /// `ctx.value(value, converter, add_param)`.
    pub fn value(
        &mut self,
        value: &Bound<'py, PyAny>,
        converter: Converter<'_, 'py>,
        add_param: bool,
    ) -> PyResult<()> {
        let py = self.py;
        let c = self.c;
        let converted: Bound<'py, PyAny> = match converter {
            Converter::Fn(f) => f.call1((value,))?,
            Converter::Default => match &mut self.state.flags.converter {
                Conv::None => value.clone(),
                Conv::Callable(f) => f.bind(py).call1((value,))?,
                Conv::Field { field, plan } => {
                    let field = field.bind(py);
                    let plan = match plan {
                        Some(p) => *p,
                        None => *plan.insert(convert::plan(field, c)?),
                    };
                    match convert::apply(plan, value, c) {
                        Some(same) => same,
                        None => field.call_method1(intern!(py, "db_value"), (value,))?,
                    }
                }
            },
            Converter::NoConvert => value.clone(),
        };
        // A plain scalar is neither a Node nor a Model class.
        if !is_plain_scalar(&converted) {
            if isa(&converted, &c.node)? {
                return self.with(Over::default().converter(Conv::None), |ctx| {
                    ctx.sql(&converted)
                });
            }
            if crate::classes::is_model(&converted, c)? {
                return self.with(Over::default().scope(SCOPE_COLUMN), |ctx| {
                    ctx.sql(&converted)
                });
            }
        }
        if self.state.flags.value_literals {
            let lit = query_val_transform(&converted, c)?;
            self.sql.push_str(&lit);
            return Ok(());
        }
        self.values.push(converted.unbind());
        if add_param {
            self.placeholder();
        }
        Ok(())
    }

    /// Run a Python hook that expects a peewee `Context` (e.g.
    /// `Database.default_values_insert(ctx)`) on a throw-away peewee context
    /// carrying our current state, then splice its output into ours.
    pub fn via_python_ctx<F>(&mut self, f: F) -> PyResult<()>
    where
        F: FnOnce(&Bound<'py, PyAny>) -> PyResult<()>,
    {
        let pctx = self.python_ctx()?;
        f(&pctx)?;
        let (sql, params): (String, Vec<Py<PyAny>>) = pctx.call_method0("query")?.extract()?;
        self.sql.push_str(&sql);
        self.values.extend(params);
        Ok(())
    }

    /// A throw-away peewee `Context` carrying our dialect settings and current
    /// state, for Python hooks that take a `ctx` argument.
    pub fn python_ctx(&self) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        // Rebuild the settings dict peewee would hold at this point: dialect
        // options plus the current per-scope flags.
        let kwargs = self.dialect.raw.bind(py).copy()?;
        let fl = &self.state.flags;
        match fl.converter.callable(py)? {
            Some(c) => kwargs.set_item("converter", c)?,
            None => kwargs.set_item("converter", py.None())?,
        }
        kwargs.set_item("in_expr", fl.in_expr)?;
        kwargs.set_item("in_function", fl.in_function)?;
        kwargs.set_item("bare_subquery", fl.bare_subquery)?;
        kwargs.set_item("in_projection", fl.in_projection)?;
        kwargs.set_item("subquery", fl.subquery)?;
        kwargs.set_item("is_fk_expr", fl.is_fk_expr)?;
        kwargs.set_item("value_literals", fl.value_literals)?;
        let pctx = self.c.context.bind(py).call((), Some(&kwargs))?;
        let state_cls = py.import("peewee")?.getattr(intern!(py, "State"))?;
        // peewee 4: State(scope, parentheses, settings), settings as a dict.
        let st = state_cls.call1((self.state.scope, self.state.parentheses, kwargs.copy()?))?;
        pctx.setattr("state", st)?;
        Ok(pctx)
    }

    pub fn unsupported(&self, what: &str) -> PyErr {
        Unsupported::new_err(what.to_string())
    }

    pub fn finish(self) -> (String, Vec<Py<PyAny>>) {
        (self.sql, self.values)
    }
}

/// One quoted `Entity` path part, written to `sql`.
#[inline]
fn push_quoted(sql: &mut String, (open, close): (char, char), part: &str) {
    sql.reserve(part.len() + 8);
    sql.push(open);
    if part.contains(open) {
        let mut both = String::with_capacity(open.len_utf8() + close.len_utf8());
        both.push(open);
        both.push(close);
        let mut buf = [0u8; 4];
        sql.push_str(&part.replace(&*open.encode_utf8(&mut buf), &both));
    } else {
        sql.push_str(part);
    }
    sql.push(close);
}

/// peewee's `_query_val_transform` (used when `value_literals` is set).
fn query_val_transform(v: &Bound<'_, PyAny>, c: &Classes) -> PyResult<String> {
    let py = v.py();
    if v.is_instance_of::<PyString>()
        || isa(v, &c.datetime)?
        || isa(v, &c.date)?
        || isa(v, &c.time)?
    {
        return Ok(format!("'{}'", v.str()?.to_str()?.replace('\'', "''")));
    }
    if v.is_instance_of::<pyo3::types::PyBytes>() {
        let decoded = match v.call_method1("decode", ("utf8",)) {
            Ok(s) => s,
            Err(_) => v.call_method1("decode", ("raw_unicode_escape",))?,
        };
        return Ok(format!(
            "'{}'",
            decoded.str()?.to_str()?.replace('\'', "''")
        ));
    }
    if v.is_instance_of::<pyo3::types::PyInt>() {
        // int('%s' % int(v)) also maps bool -> 0/1
        let i = py
            .import("builtins")?
            .getattr(intern!(py, "int"))?
            .call1((v,))?;
        return Ok(i.str()?.to_str()?.to_string());
    }
    if v.is_none() {
        return Ok("NULL".to_string());
    }
    Ok(v.str()?.to_str()?.to_string())
}
