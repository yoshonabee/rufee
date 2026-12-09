"""The ``peewee.Context`` subclass that routes top-level renders to Rust."""

from __future__ import annotations

import logging
import os
import sys
import threading
import types
from time import perf_counter_ns
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import warnings
from dataclasses import dataclass, field

import peewee

from rufee import _native
from rufee._native import Unsupported

# Captured at import time: test harnesses may rebind ``peewee.Context`` to
# ``rufee.Context`` and we must keep rendering the reference with the original.
_PeeweeContext = peewee.Context
_PeeweeState = peewee.State

log = logging.getLogger("rufee")

SUPPORTED_PEEWEE = "4.5."

MODE_RUST = "rust"      # render with Rust, fall back to peewee when unsupported
MODE_SHADOW = "shadow"  # render with peewee, then Rust; log mismatches, return peewee's result
MODE_OFF = "off"        # pure pass-through to peewee


@dataclass
class _Config:
    mode: str = MODE_RUST
    fallback: bool = True
    # Whether mismatch logs carry the SQL strings (see _mismatch_details).
    log_sql: bool = True
    # Whether a query rendered by Rust is timed and counted (see configure).
    stats: bool = True
    # Set when peewee's version is outside the supported range.
    version_ok: bool = True


@dataclass
class Stats:
    """Counters, mostly for tests and for shadow-mode monitoring.

    The ``*_ns`` counters add up render time in nanoseconds (``perf_counter_ns``)
    for the queries counted by their namesake, so ``shadow_peewee_ns /
    shadow_rust_ns`` is the speedup on the application's own queries.
    """

    rust: int = 0        # queries rendered by Rust and returned
    fallback: int = 0    # queries rendered by peewee after Rust declined or raised
    errors: int = 0      # of those, Rust raised (not Unsupported): a Rust bug
    rejected: int = 0    # peewee raised too (shadow: peewee raised): an invalid query
    shadow: int = 0      # shadow comparisons performed
    mismatch: int = 0    # shadow comparisons that differed
    mismatch_sql: int = 0     # of those, the SQL strings differed
    mismatch_params: int = 0  # of those, same SQL but the parameters differed
    rust_ns: int = 0          # Rust render time of the queries counted in `rust`
    fallback_ns: int = 0      # peewee render time of the queries counted in `fallback`
    shadow_rust_ns: int = 0   # Rust render time of the queries counted in `shadow`
    shadow_peewee_ns: int = 0  # peewee render time of the same queries
    iterators_replayed: int = 0  # one-shot iterators replayed to a second render (see docs)
    defaults_replayed: int = 0   # callable default values replayed to the Rust render in shadow
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _bump(self, name: str) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + 1)

    def _add(self, **deltas: int) -> None:
        with self._lock:
            for name, delta in deltas.items():
                setattr(self, name, getattr(self, name) + delta)

    def reset(self) -> None:
        with self._lock:
            for name in _COUNTERS:
                setattr(self, name, 0)

    def snapshot(self) -> dict[str, int]:
        """All counters, read together under the lock."""
        with self._lock:
            return {name: getattr(self, name) for name in _COUNTERS}


_COUNTERS = (
    "rust", "fallback", "errors", "rejected", "shadow", "mismatch",
    "mismatch_sql", "mismatch_params",
    "rust_ns", "fallback_ns", "shadow_rust_ns", "shadow_peewee_ns",
    "iterators_replayed", "defaults_replayed",
)


stats = Stats()
_config = _Config()


def _env_mode() -> str:
    mode = os.environ.get("RUFEE_MODE", MODE_RUST).lower()
    if mode not in (MODE_RUST, MODE_SHADOW, MODE_OFF):
        warnings.warn(f"RUFEE_MODE={mode!r} is not one of rust/shadow/off; using rust")
        mode = MODE_RUST
    return mode


def _env_fallback() -> bool:
    return os.environ.get("RUFEE_FALLBACK", "1") not in ("0", "false", "no")


def _env_log_sql() -> bool:
    return os.environ.get("RUFEE_LOG_SQL", "1") not in ("0", "false", "no")


def configure(
    *,
    mode: str | None = None,
    fallback: bool | None = None,
    log_sql: bool | None = None,
    stats: bool | None = None,
) -> None:
    """Change how :class:`Context` behaves.

    ``mode``: ``"rust"`` (default), ``"shadow"`` or ``"off"``.
    ``fallback``: when ``False`` (strict), an unsupported node raises
    :class:`rufee.Unsupported` instead of falling back to peewee.
    ``log_sql``: when ``False``, shadow-mismatch logs leave out the SQL strings
    and excerpts and keep only positions, lengths, counts and types.
    ``stats``: when ``False``, a query rendered by Rust in ``"rust"`` mode is
    neither timed nor counted, so ``stats.rust`` and ``stats.rust_ns`` stay
    where they are. Fallbacks, errors and everything in shadow mode are still
    counted.

    Defaults come from the ``RUFEE_MODE``, ``RUFEE_FALLBACK``,
    ``RUFEE_LOG_SQL`` and ``RUFEE_STATS`` environment variables.
    """
    if mode is not None:
        if mode not in (MODE_RUST, MODE_SHADOW, MODE_OFF):
            raise ValueError(f"mode must be rust/shadow/off, got {mode!r}")
        _config.mode = mode
    if fallback is not None:
        _config.fallback = bool(fallback)
    if log_sql is not None:
        _config.log_sql = bool(log_sql)
    if stats is not None:
        _config.stats = bool(stats)


def _env_stats() -> bool:
    return os.environ.get("RUFEE_STATS", "1") not in ("0", "false", "no")


def _check_version() -> None:
    version = getattr(peewee, "__version__", "")
    if version.startswith(SUPPORTED_PEEWEE):
        return
    if os.environ.get("RUFEE_FORCE") == "1":
        log.warning("rufee: peewee %s is untested (supports %sx); RUFEE_FORCE=1 set",
                    version, SUPPORTED_PEEWEE)
        return
    _config.version_ok = False
    log.warning("rufee: peewee %s is not supported (need %sx); rufee.Context is a "
                "pass-through. Set RUFEE_FORCE=1 to override.", version, SUPPORTED_PEEWEE)


def _reference_render(query, scope, parentheses, settings):
    """Render with peewee's own Context, reproducing the caller's initial state."""
    ctx = _PeeweeContext(**settings)
    ctx.state = _PeeweeState(scope, parentheses, dict(settings))
    return ctx.sql(query).query()


def _record(slot):
    slot.used = True
    for item in slot.original:
        slot.buffer.append(item)
        yield item


def _replay(slot):
    # Items the first render consumed, then whatever it left in the source.
    yield from tuple(slot.buffer)
    yield from _record(slot)


def _given_back(source, items):
    def items_then_source():
        yield from items
        yield from source
    if isinstance(source, types.GeneratorType):
        return items_then_source()
    return _IteratorProxy(items_then_source(), source)


class _IteratorProxy:
    """Stands in for a one-shot iterator that is not a generator.

    peewee treats generators and other iterators differently
    (``types.GeneratorType`` is in ``multi_types``, ``map`` and ``zip`` are
    not), so a generator is replaced by a generator and anything else by this
    plain iterator. ``str`` and ``repr`` are the source's, so a converter that
    turns the iterator itself into a string sees what it would see without
    rufee.
    """

    __slots__ = ("_items", "source")

    def __init__(self, items, source):
        self._items = items
        self.source = source

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._items)

    def __repr__(self):
        return repr(self.source)

    def __str__(self):
        return str(self.source)


class _Slot:
    """One place in a query tree that holds a one-shot iterator."""

    __slots__ = ("container", "key", "original", "buffer", "used")

    def __init__(self, container, key, original):
        self.container = container
        self.key = key
        self.original = original
        self.buffer = []
        self.used = False  # peewee's render iterated it

    def _install(self, items):
        if not isinstance(self.original, types.GeneratorType):
            items = _IteratorProxy(items, self.original)
        self.container[self.key] = items
        return items

    def record(self):
        return self._install(_record(self))

    def replay(self):
        return self._install(_replay(self))

    def restore(self):
        self.container[self.key] = self.original


class _TupleSlot:
    """A tuple rebuilt around the replaced iterators it (indirectly) holds."""

    __slots__ = ("container", "key", "original", "items", "make")

    def __init__(self, container, key, original, items, make):
        self.container = container
        self.key = key
        self.original = original
        self.items = items
        self.make = make

    def rebuild(self):
        self.container[self.key] = self.make(self.items)

    def restore(self):
        self.container[self.key] = self.original


# Leaves of the walk: shared model metadata (fields, tables, model instances)
# and nodes whose payload is a parameter. A ``Value`` decides at construction
# whether to unpack its value (generators included), so a non-unpacked value is
# an opaque parameter and only the unpacked ``values`` can hold nodes.
_LEAF_NODES = (peewee.Field, peewee.Table, peewee.Model, peewee.Entity)
_SCALARS = (str, bytes, bytearray, int, float, bool, type(None))


# Held while a query's iterators are swapped (shadow mode, queries holding
# one-shot input only). Re-entrant: a callable default may run a query.
_ONESHOT_LOCK = threading.RLock()


class _OneShots:
    """Make every one-shot iterator in a query survive two renders.

    peewee renders iterables it is handed by iterating them: insert rows,
    ``Case`` branches, ``ValuesList`` rows and columns, ``SQL`` params, insert
    columns, and any generator in a node position (peewee wraps a raw value
    in ``Value``, which unpacks generators). Shadow mode renders twice, so a
    generator or other iterator anywhere in the tree would be empty for the
    second render. The executed render is peewee's and comes first, so the
    executed SQL is always right; replaying keeps the Rust render comparable.

    Before peewee renders, every iterator reachable from the query is swapped
    for one that records what it yields; before Rust renders, for one that
    replays it. Afterwards the original iterators are put back, consumed as
    far as peewee consumed them, which is the state they are in without rufee.

    Iterators in parameter positions (update and insert values, ``SQL``
    params, a ``Value`` that is not unpacked) are left alone: peewee passes
    them to the driver as they are instead of iterating them.
    """

    __slots__ = ("slots", "tuples", "proxies", "_seen")

    def __init__(self, query):
        self.slots = []
        self.tuples = []  # post-order: inner tuples are rebuilt before outer ones
        self.proxies = {}  # id(stand-in) -> (stand-in, original)
        self._seen = set()
        self._node(query)
        del self._seen

    def __bool__(self):
        return bool(self.slots)

    # -- walk ------------------------------------------------------------------

    def _visit(self, container, key, value, param=False):
        """Find the one-shot iterators in ``value``, which ``container[key]`` holds."""
        if isinstance(value, _SCALARS):
            return
        if isinstance(value, Iterator):
            if not param:
                self.slots.append(_Slot(container, key, value))
            return
        if isinstance(value, peewee.Node):
            self._node(value)
            return
        if id(value) in self._seen:
            return
        if isinstance(value, list):
            self._seen.add(id(value))
            for i, item in enumerate(value):
                self._visit(value, i, item, param)
        elif isinstance(value, dict):
            self._seen.add(id(value))
            for k, item in list(value.items()):
                self._visit(value, k, item, param)
        elif isinstance(value, tuple):
            self._tuple(container, key, value, param)

    def _tuple(self, container, key, value, param):
        if type(value) is tuple:
            make = tuple
        elif hasattr(type(value), "_make"):  # namedtuple
            make = type(value)._make
        else:
            return
        items = list(value)
        before = (len(self.slots), len(self.tuples))
        for i, item in enumerate(items):
            self._visit(items, i, item, param)
        if (len(self.slots), len(self.tuples)) != before:
            self.tuples.append(_TupleSlot(container, key, value, items, make))

    def _node(self, node):
        if isinstance(node, _LEAF_NODES) or id(node) in self._seen:
            return
        self._seen.add(id(node))
        attrs = getattr(node, "__dict__", None)
        if not attrs:
            return
        if isinstance(node, peewee.Value):
            if node.multi:
                self._visit(attrs, "values", attrs.get("values"))
            return
        for name, value in list(attrs.items()):
            self._visit(attrs, name, value, param=self._is_param(node, name, value))

    @staticmethod
    def _is_param(node, name, value):
        """Whether the items of ``node.<name>`` are parameters, not nodes to render."""
        if name == "_update" and isinstance(node, (peewee.Update, peewee.OnConflict)):
            return True  # {column: value}: non-node values become parameters
        if name == "params" and isinstance(node, peewee.SQL):
            # The params are iterated, then each one is a parameter.
            return not isinstance(value, Iterator)
        if name == "_insert" and isinstance(node, peewee.Insert):
            # Rows (or the dict of a single row) hold parameters; an iterator
            # of rows is consumed by the render and must be replayed.
            return not isinstance(value, Iterator)
        return False

    # -- phases ----------------------------------------------------------------

    def _rebuild_tuples(self):
        for t in self.tuples:
            t.rebuild()

    def record(self):
        for slot in self.slots:
            proxy = slot.record()
            self.proxies[id(proxy)] = (proxy, slot.original)
        self._rebuild_tuples()

    @property
    def consumed(self) -> int:
        """How many of the iterators peewee's render actually iterated."""
        return sum(slot.used for slot in self.slots)

    def replay(self):
        for slot in self.slots:
            proxy = slot.replay()
            self.proxies[id(proxy)] = (proxy, slot.original)
        self._rebuild_tuples()

    def give_back(self, consumed) -> int:
        """Hand peewee the items a failed Rust render read from one-shot iterators.

        ``consumed`` lists ``(iterator, items)`` in the order Rust read them.
        Every place holding one of those iterators gets one shared stand-in
        that yields the items Rust read, then whatever is left in the
        iterator, so peewee's render reads the same items, in its own order,
        as it would have without the Rust attempt. Returns how many iterators
        were given back.
        """
        items = {}
        for iterator, read in consumed:
            entry = items.setdefault(id(iterator), [iterator, []])
            entry[1].extend(read)
        stand_ins = {}
        for slot in self.slots:
            entry = items.get(id(slot.original))
            if entry is None:
                continue
            stand_in = stand_ins.get(id(slot.original))
            if stand_in is None:
                stand_in = _given_back(*entry)
                stand_ins[id(slot.original)] = stand_in
                self.proxies[id(stand_in)] = (stand_in, slot.original)
            slot.container[slot.key] = stand_in
        self._rebuild_tuples()
        return len(stand_ins)

    def restore(self):
        for slot in self.slots:
            slot.restore()
        for t in reversed(self.tuples):
            t.restore()

    def unwrap(self, params):
        """Put the original object back where a stand-in iterator became a parameter."""
        if not self.proxies:
            return params
        # The proxies are kept alive in the map, so an id cannot be reused.
        return [self.proxies[id(p)][1] if id(p) in self.proxies else p
                for p in params]


class _DefaultReplay:
    """Make both shadow renders of an insert see the same callable defaults.

    peewee and the Rust renderer both fill a column missing from an insert row
    with ``query.get_default_data()[column]``, calling it when it is callable
    (``uuid4``, ``datetime.now``, an id generator). Shadow mode renders twice,
    so each call would produce a different value and every such insert would
    report a params mismatch. This records the values returned during peewee's
    render, which is the one executed, and hands the same values, in the same
    order per column, to the Rust render.

    The override is an attribute on a private shallow clone of the query
    (``self.query``), which both renders use instead of the caller's query: not
    a change to ``model._meta.defaults``, which every thread inserting into the
    table shares, and not an attribute on the caller's query, which several
    threads may render at once. Both renderers look ``get_default_data`` up on
    the instance.
    """

    _MISSING = object()

    def __init__(self, query):
        self.query = query
        self.active = False
        self.replayed = 0  # recorded values handed to the Rust render
        get_default_data = getattr(query, "get_default_data", None)
        if get_default_data is None:
            return
        defaults = get_default_data()
        if not defaults or not any(isinstance(v, Callable) for v in defaults.values()):
            return
        self.active = True
        self.query = query.clone()
        self.recording = {}
        self.replaying = {}
        for column, value in defaults.items():
            if isinstance(value, Callable):
                queue = deque()
                self.recording[column] = self._recorder(value, queue)
                self.replaying[column] = self._replayer(value, queue)
            else:
                self.recording[column] = self.replaying[column] = value

    @staticmethod
    def _recorder(default, queue):
        def record():
            value = default()
            queue.append(value)
            return value
        return record

    def _replayer(self, default, queue):
        # An empty queue means the Rust render needs more defaults than
        # peewee's render used. A fresh value then makes the params differ, so
        # the disagreement still shows up as a mismatch.
        def replay():
            if queue:
                self.replayed += 1
                return queue.popleft()
            return default()
        return replay

    @contextmanager
    def _serving(self, defaults):
        if not self.active:
            yield
            return
        query = self.query
        previous = query.__dict__.get("get_default_data", self._MISSING)
        query.get_default_data = lambda: defaults
        try:
            yield
        finally:
            if previous is self._MISSING:
                del query.get_default_data
            else:
                query.get_default_data = previous

    def record(self):
        return self._serving(self.recording if self.active else None)

    def replay(self):
        return self._serving(self.replaying if self.active else None)


# Frames skipped when looking for the code that ran the query: peewee is a
# single module (peewee.py), playhouse and rufee are packages.
_INTERNAL_FILES = frozenset({os.path.abspath(peewee.__file__)})
_INTERNAL_DIRS = (os.path.dirname(os.path.abspath(__file__)) + os.sep,)
_SQL_EXCERPT = 60
_SQL_MAX = 4000


def _is_internal(filename: str) -> bool:
    path = os.path.abspath(filename)
    if path in _INTERNAL_FILES or path.startswith(_INTERNAL_DIRS):
        return True
    # playhouse ships next to peewee.py, as its own package
    return f"{os.sep}playhouse{os.sep}" in path


def _callsite() -> str | None:
    """``file:line in function`` of the first frame outside peewee / playhouse / rufee."""
    frame = sys._getframe(1)
    while frame is not None:
        code = frame.f_code
        if not _is_internal(code.co_filename):
            return f"{code.co_filename}:{frame.f_lineno} in {code.co_name}"
        frame = frame.f_back
    return None


def _clip(sql: str) -> str:
    return sql if len(sql) <= _SQL_MAX else sql[:_SQL_MAX] + "..."


def _mismatch_details(query, rust, ref) -> dict:
    """What differs between the Rust and the peewee render, without parameter values.

    Parameter values are user data (emails, addresses, tokens) and are never
    copied into the log; only their position, count and type are. The SQL
    strings normally contain no values either, because peewee renders every
    value as a placeholder and the database driver fills them in later. They
    do contain values the application inlined itself (``SQL("... 'x'")``,
    ``value_literals``), and a Rust bug that inlines a value instead of
    emitting a placeholder shows up in ``rust_sql``. ``log_sql=False`` drops
    the strings for applications that cannot accept that.
    """
    rsql, rparams = rust
    psql, pparams = ref
    details = {"query_type": type(query).__name__, "callsite": _callsite()}
    if rsql != psql:
        n = min(len(rsql), len(psql))
        pos = next((i for i in range(n) if rsql[i] != psql[i]), n)
        details.update(
            diff="sql",
            offset=pos,
            rust_sql_length=len(rsql),
            peewee_sql_length=len(psql),
            rust_param_count=len(rparams),
            peewee_param_count=len(pparams),
        )
        if _config.log_sql:
            start = max(0, pos - _SQL_EXCERPT)
            details.update(
                rust_excerpt=rsql[start:pos + _SQL_EXCERPT],
                peewee_excerpt=psql[start:pos + _SQL_EXCERPT],
                rust_sql=_clip(rsql),
                peewee_sql=_clip(psql),
            )
        return details
    rparams, pparams = list(rparams), list(pparams)
    n = min(len(rparams), len(pparams))
    index = next((i for i in range(n) if rparams[i] != pparams[i]), n)
    details.update(
        diff="params",
        param_index=index,
        rust_param_count=len(rparams),
        peewee_param_count=len(pparams),
        rust_param_type=type(rparams[index]).__name__ if index < len(rparams) else None,
        peewee_param_type=type(pparams[index]).__name__ if index < len(pparams) else None,
    )
    if _config.log_sql:
        details["sql"] = _clip(psql)
    return details


def _log_fallback(query, exc):
    if log.isEnabledFor(logging.DEBUG):
        log.debug("rufee: fallback", extra={"rufee": {
            "query_type": type(query).__name__,
            "callsite": _callsite(),
            "reason": f"{type(exc).__name__}: {exc}",
        }})


def _log_renderer_error(query, exc):
    log.warning("rufee: renderer error", extra={"rufee": {
        "query_type": type(query).__name__,
        "callsite": _callsite(),
        "error": f"{type(exc).__name__}: {exc}",
    }})


class Context(_PeeweeContext):
    """Drop-in ``peewee.Context`` whose top-level query rendering runs in Rust.

    Assign it to ``Database.context_class``. Every other use of the context
    (DDL generation, nested ``__sql__`` calls, ``literal``/``value``/alias
    management) is inherited from peewee unchanged.
    """

    def sql(self, obj):
        # Intercept only a *fresh, top-level* render of a query object. Anything
        # nested (peewee's own __sql__ methods calling ctx.sql on children) or
        # any non-query node (DDL, bare expressions) takes peewee's path.
        if (
            not self._sql
            and not self.stack
            and _config.version_ok
            and _config.mode != MODE_OFF
            and isinstance(obj, peewee.BaseQuery)
        ):
            return self._render_query(obj)
        return super().sql(obj)

    def _render_query(self, query):
        if _config.mode == MODE_SHADOW:
            return self._render_shadow(query)
        state = self.state
        counted = _config.stats
        try:
            if counted:
                start = perf_counter_ns()
                result = _native.render(query, state.scope, state.parentheses, state.settings)
                rust_ns = perf_counter_ns() - start
            else:
                result = _native.render(query, state.scope, state.parentheses, state.settings)
        except Unsupported as exc:
            return self._fallback(query, exc)
        except Exception as exc:  # noqa: BLE001 - any Rust-side failure is a fallback
            # Usually a legitimate error peewee raises too (ValueError from an
            # on-conflict hook, "FOR UPDATE not supported", "no rows to
            # insert", ...): peewee's own renderer raises it again during the
            # fallback, the caller usually sees it, and it is counted in `rejected`.
            # When peewee renders the query fine instead, the Rust side has a
            # bug: the result is still correct, but it is counted in `errors`
            # and worth a warning.
            self._fallback(query, exc, rust_error=True)
            _log_renderer_error(query, exc)
            return self
        # `stats._add(rust=1, rust_ns=rust_ns)`, spelled out like `_emit` below:
        # this runs for every query, and the generic helpers cost about as much
        # as rendering a small one.
        if counted:
            with stats._lock:
                stats.rust += 1
                stats.rust_ns += rust_ns
        self._sql.append(result[0])
        self._values.extend(result[1])
        return self

    def _render_shadow(self, query):
        """Render with peewee, whose result is executed, then compare Rust's.

        peewee goes first so that the executed SQL is exactly what peewee
        alone would produce, whatever the query holds: anything consumed or
        generated during a render is consumed or generated by peewee, as
        without rufee. One-shot iterators and callable insert defaults are
        recorded during that render and replayed to the Rust render, which
        only has to produce the same output.
        """
        state = self.state
        settings = state.settings
        defaults = _DefaultReplay(query)
        query = defaults.query  # a private clone when defaults are replayed
        oneshots = _OneShots(query)
        if not oneshots:
            return self._shadow_renders(query, oneshots, defaults)
        # Swapping iterators edits nodes the caller owns. Two threads rendering
        # the same query at once would each take the other's stand-in for the
        # original and could leave one installed, so these renders take turns
        # and walk the tree again once they hold the lock.
        with _ONESHOT_LOCK:
            return self._shadow_renders(query, _OneShots(query), defaults)

    def _shadow_renders(self, query, oneshots, defaults):
        state = self.state
        settings = state.settings
        try:
            oneshots.record()
            with defaults.record():
                start = perf_counter_ns()
                try:
                    sql, params = _reference_render(
                        query, state.scope, state.parentheses, settings)
                except Exception:
                    stats._bump("rejected")
                    raise
                peewee_ns = perf_counter_ns() - start
            params = oneshots.unwrap(params)

            consumed = oneshots.consumed  # before Rust iterates anything
            oneshots.replay()
            with defaults.replay():
                start = perf_counter_ns()
                try:
                    rust = _native.render(query, state.scope, state.parentheses, settings)
                except Unsupported as exc:
                    if not _config.fallback:
                        raise
                    _log_fallback(query, exc)
                    stats._add(fallback=1, fallback_ns=peewee_ns)
                    return self._emit((sql, params))
                except Exception as exc:  # noqa: BLE001 - a Rust bug, peewee's result stands
                    if not _config.fallback:
                        raise
                    _log_fallback(query, exc)
                    stats._add(fallback=1, errors=1, fallback_ns=peewee_ns)
                    _log_renderer_error(query, exc)
                    return self._emit((sql, params))
                rust_ns = perf_counter_ns() - start
        finally:
            oneshots.restore()

        rust = (rust[0], oneshots.unwrap(list(rust[1])))
        ref = (sql, params)
        counts = {
            "shadow": 1,
            "shadow_rust_ns": rust_ns,
            "shadow_peewee_ns": peewee_ns,
            "iterators_replayed": consumed,
            "defaults_replayed": defaults.replayed,
        }
        mismatch = (rust[0], rust[1]) != (sql, list(params))
        if mismatch:
            counts["mismatch"] = 1
            counts["mismatch_sql" if rust[0] != sql else "mismatch_params"] = 1
        stats._add(**counts)
        if mismatch:
            log.warning("rufee: shadow mismatch",
                        extra={"rufee": _mismatch_details(query, rust, ref)})
        return self._emit(ref)

    def _emit(self, result):
        sql, params = result
        self._sql.append(sql)
        self._values.extend(params)
        return self

    def _fallback(self, query, exc, *, rust_error=False):
        if not _config.fallback:
            raise exc
        # Logged before peewee renders, so a query peewee rejects is logged too.
        # Some of those never reach the caller: peewee's Insert swallows its own
        # "no rows to insert" error at execute time.
        _log_fallback(query, exc)
        consumed = getattr(exc, _native.CONSUMED_ATTR, None)
        if consumed:
            # Rust read one-shot input before it gave up: peewee must still
            # see it. Swapping edits the caller's nodes, hence the lock.
            with _ONESHOT_LOCK:
                oneshots = _OneShots(query)
                given = oneshots.give_back(consumed)
                first = len(self._values)
                try:
                    result = self._peewee_fallback(query, rust_error, given)
                finally:
                    oneshots.restore()
                self._values[first:] = oneshots.unwrap(self._values[first:])
                return result
        return self._peewee_fallback(query, rust_error, 0)

    def _peewee_fallback(self, query, rust_error, given):
        start = perf_counter_ns()
        try:
            result = super().sql(query)
        except Exception:
            stats._bump("rejected")
            raise
        counts = {"fallback": 1, "fallback_ns": perf_counter_ns() - start}
        if rust_error:
            counts["errors"] = 1
        if given:
            counts["iterators_replayed"] = given
        stats._add(**counts)
        return result

_config.mode = _env_mode()
_config.fallback = _env_fallback()
_config.log_sql = _env_log_sql()
_config.stats = _env_stats()
_check_version()
