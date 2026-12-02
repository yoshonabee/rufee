# Migrating an application to rufee

This guide takes an existing peewee 4.5 application from "rufee installed" to
"rufee rendering production traffic", through shadow mode. Installation itself
is in [`installation.md`](installation.md).

The short version:

| phase | `RUFEE_MODE` | who renders the SQL that runs | what you learn |
|---|---|---|---|
| 0. wired, off | `off` | peewee | the deploy itself is safe |
| 1. shadow | `shadow` | peewee (Rust renders too, for comparison) | whether Rust renders your queries byte-identically |
| 2. rust | `rust` | Rust, peewee for anything unsupported | the speed-up |

Every step is reversible by changing `RUFEE_MODE` and restarting, or with
`rufee.configure(mode=...)` at runtime.

## Why shadow mode first

rufee renders peewee's whole test-suite byte-identically, plus a hypothesis
grammar of random queries. That is a strong spec, but not a complete one: real
applications build query shapes neither covers (a stray trailing comma turning
a `where()` argument into a one-element tuple was found exactly this way). A
wrong render can read or write the wrong rows without raising, so it is cheaper
to find the gaps while peewee's output is still the one being executed.

## Phase 0: wire it in, off

1. Add the dependency: `pip install rufee` / `uv add rufee`. rufee requires
   `peewee>=4.5.3,<4.6`.
2. Swap `context_class` behind a switch so the deploy changes nothing by
   default:

   ```python
   import os

   import rufee

   if os.environ.get("RUFEE_MODE", "off") != "off":
       MyDatabase.context_class = rufee.Context
   ```

   `RUFEE_MODE` is also read by rufee itself at import, so the same variable
   selects `shadow` or `rust`.
3. Configure the `rufee` logger and export the counters (next two sections)
   before turning anything on. Shadow mode without them is invisible.

## What rufee reports

### Counters: `rufee.stats`

Per process, cumulative since start (or since `rufee.stats.reset()`).
`rufee.stats.snapshot()` returns all of them at once:

| counter | incremented when | expected |
|---|---|---|
| `rust` | a query was rendered by Rust and that result was used (`rust` mode) | most queries |
| `shadow` | a query was rendered both ways and compared (`shadow` mode) | most queries |
| `mismatch` | the comparison differed; peewee's result was used | **0** |
| `mismatch_sql` | of `mismatch`, the SQL strings differed | **0** |
| `mismatch_params` | of `mismatch`, the SQL was identical but the parameters differed | **0** |
| `fallback` | Rust declined or raised; peewee rendered the query | low, steady |
| `errors` | of `fallback`, the ones where Rust raised instead of declining: a rufee bug | **0** |
| `rejected` | peewee raised too (in `shadow` mode: peewee raised, Rust was not run): the query itself is invalid | whatever your code does |
| `iterators_replayed` | a one-shot iterator read by one render was replayed to a second one: to the Rust render in shadow mode, or to peewee's fallback render after Rust read it and gave up (see *One-shot input and defaults in shadow mode*) | whatever your code does |
| `defaults_replayed` | shadow mode gave the Rust render a callable default value recorded during peewee's render | whatever your code does |

`errors` counts only Rust exceptions on queries peewee renders fine, the same
queries logged as `rufee: renderer error`. When peewee raises too, the query is
invalid with or without rufee (`FOR UPDATE` on sqlite, an empty
`insert_many([])`) and it is counted in `rejected` instead, not in `fallback`
or `errors`. The caller usually sees peewee's exception, but not always: peewee
swallows its own "no rows to insert" error when an empty insert is executed, so
a steady `rejected` count with no visible errors is normal for code that runs
`insert_many` on lists that can be empty.

`mismatch_sql` and `mismatch_params` split `mismatch` so a dashboard shows the
kind without opening the logs. A SQL mismatch is a rendering difference
(parentheses, quoting, clause order). A params mismatch with identical SQL is
a value in the wrong position or converted differently (column order in
`insert_many`, a `db_value` converter); it can write wrong data without any SQL
difference.

`iterators_replayed` and `defaults_replayed` show that the shadow-mode replay
is exercised: a non-zero value together with `mismatch` at 0 means those
queries were compared and agreed, rather than never reached.

#### Render time

Four more counters add up render time in nanoseconds (`time.perf_counter_ns`),
for the queries counted by their namesake:

| counter | time spent | mode |
|---|---|---|
| `shadow_rust_ns` | rendering with Rust the queries counted in `shadow` | shadow |
| `shadow_peewee_ns` | rendering with peewee the same queries | shadow |
| `rust_ns` | rendering with Rust the queries counted in `rust` | rust |
| `fallback_ns` | rendering with peewee the queries counted in `fallback` | rust, shadow |

`shadow_peewee_ns / shadow_rust_ns` is the speed-up on your own queries, measured
on the same set of queries before you switch. `shadow_rust_ns / shadow` is the
average cost shadow mode adds to each query. After the switch, `rust_ns / rust`
is the average render time, and `fallback_ns` shows how much time still goes to
peewee. Time spent on a Rust attempt that then falls back is not counted.

Exported as counters, the per-second rate of a `*_ns` counter is nanoseconds of
rendering per second; divide by the rate of its namesake for a per-query
average.

Counters are plain integers in each process. To get them into a metrics system,
send the delta periodically:

```python
import os
import threading
import time

import rufee

_started_in_pid = None


def _report_forever(send, interval=60):
    last = rufee.stats.snapshot()
    while True:
        time.sleep(interval)
        now = rufee.stats.snapshot()
        for name, value in now.items():
            if value != last[name]:
                send(name, value - last[name])   # e.g. statsd incr, Prometheus counter inc
        last = now


def start_rufee_reporter(send):
    """Call from code that runs in every worker process, e.g. on first request."""
    global _started_in_pid
    if _started_in_pid == os.getpid():
        return
    _started_in_pid = os.getpid()
    threading.Thread(target=_report_forever, args=(send,), daemon=True).start()
```

Start the thread in each worker *after* it forks: a thread started in a
pre-fork master does not exist in the children. If several kinds of processes
(web workers, background jobs) report to the same metric, label them, since
their query shapes differ a lot.

### Logs: the `rufee` logger

rufee logs through the standard `logging` module, logger name `rufee`. Set its
level like any other library logger, e.g. in a `dictConfig`:

```python
LOGGING["loggers"]["rufee"] = {"level": "WARNING"}
```

| message | level | meaning |
|---|---|---|
| `rufee: shadow mismatch` | WARNING | Rust and peewee rendered the same query differently |
| `rufee: renderer error` | WARNING | Rust raised on a query peewee renders fine (a rufee bug; peewee's result was used) |
| `rufee: fallback` | DEBUG | every fallback and rejected query, with the reason, logged before peewee renders |
| `rufee: peewee X is not supported ...` | WARNING | the version gate fired at import; rufee is a pass-through |

The WARNING messages and `rufee: fallback` are fixed strings, so they can be
counted and grouped. Their details are in one `extra` attribute,
`record.rufee`, a dict:

| key | in | content |
|---|---|---|
| `query_type` | all | query class, e.g. `ModelSelect`, `Insert` |
| `callsite` | all | `file:line in function` of the first frame outside peewee, playhouse and rufee: the application code that ran the query |
| `error` | renderer error | `ExceptionType: message` |
| `reason` | fallback | `ExceptionType: message` of what Rust raised (`Unsupported: ...` when it declined) |
| `diff` | mismatch | `"sql"` or `"params"` |
| `offset`, `rust_sql_length`, `peewee_sql_length`, `rust_param_count`, `peewee_param_count` | mismatch, `diff="sql"` | first differing character, both lengths, both parameter counts |
| `rust_excerpt`, `peewee_excerpt` | mismatch, `diff="sql"`, `log_sql` on | 60 characters either side of the first difference |
| `rust_sql`, `peewee_sql` | mismatch, `diff="sql"`, `log_sql` on | both full statements, clipped at 4000 characters |
| `param_index`, `rust_param_count`, `peewee_param_count`, `rust_param_type`, `peewee_param_type` | mismatch, `diff="params"` | where the parameter lists first differ |
| `sql` | mismatch, `diff="params"`, `log_sql` on | the statement both sides agree on |

#### Do the logs contain user data?

**Parameter values are never logged**, only their position, count and type.

The SQL strings normally contain no values either. That is not because rufee
redacts them: peewee (and rufee) render every value as a placeholder (`%s`,
`?`) and return the values separately, and the database driver fills them in
afterwards, just before sending the query. rufee never sees the final string.

SQL strings do contain values in three cases:

| case | where the value shows up |
|---|---|
| the application inlines it: `SQL("... = 'x'")`, string formatting into `SQL()`, `value_literals=True` | both `rust_sql` and `peewee_sql` |
| the mismatch *is* Rust inlining a value instead of emitting a placeholder | `rust_sql`, `rust_excerpt`; tell-tale: `rust_param_count < peewee_param_count` |
| a Rust-only exception message (`rufee: renderer error`, `error`) | unlikely (the messages come from rufee, not from data), not guaranteed |

If the logs must not carry any of that, turn the strings off with
`RUFEE_LOG_SQL=0` or `rufee.configure(log_sql=False)`. Mismatch records then keep
`callsite`, `offset`, lengths, counts and types; reproduce the query from the
`callsite` to see the SQL (see *Triaging a mismatch*).

With a structured logging setup (structlog's `ProcessorFormatter`, a JSON
formatter that copies record attributes) the dict shows up as a nested `rufee`
field without further work. With plain `logging.Formatter`, only the message is
printed; add the details with a filter:

```python
import logging


class RufeeDetails(logging.Filter):
    def filter(self, record):
        details = getattr(record, "rufee", None)
        if details:
            record.msg = f"{record.msg} {details}"
        return True


logging.getLogger("rufee").addFilter(RufeeDetails())
```

## Phase 1: shadow

Deploy with `RUFEE_MODE=shadow`. Each top-level query is rendered by peewee,
then by Rust; the two are compared and **peewee's result is executed**, so
behaviour cannot change. peewee renders first, so anything a render consumes or
generates (iterators, callable defaults) is consumed or generated by peewee
exactly as without rufee; the Rust render gets a replay of it. The cost is the Rust render on top of peewee's: with
rufee 4–8x faster than peewee (see the README's benchmark), rendering takes
about 12–25% longer than plain peewee. Rendering is a small part of a query's
wall-clock time. `shadow_rust_ns` measures the added cost on your traffic.

Turn it on everywhere queries are built, not only in the web tier: batch jobs,
background workers and admin tools tend to build the unusual shapes.

### One-shot input and defaults in shadow mode

Rendering a query twice matters wherever a render consumes or generates
something. rufee renders with peewee first, so the executed query is always
what plain peewee produces, and replays to the Rust render what peewee's
render saw:

- **One-shot iterators.** peewee iterates some of its input while it renders:
  insert rows (`insert_many(generator)`, `insert_many(zip(...), fields=...)`,
  `Model.bulk_create`), insert `fields`, `Case(...)` branches, `ValuesList`
  rows and columns, `SQL(...)` params, and any generator in a node position
  (a function argument, a comparison operand, a `CASE` value: peewee wraps it
  in a `Value`, which unpacks generators). A generator, `map`, `zip` or other
  iterator there is consumed by the first render. Before peewee renders, rufee
  swaps every iterator reachable from the query for one that records what it
  yields, replays the recording to the Rust render, then puts the original
  iterators back, consumed exactly as far as peewee consumed them.
  Iterators in parameter positions (update and insert values, `SQL` params
  themselves, a non-generator iterator compared against a column) are not
  iterated by peewee and reach the driver unchanged. `rust` mode renders once
  and leaves all of this alone.
- **Callable defaults.** A column missing from an insert row is filled from its
  default; a callable default (`uuid4`, `datetime.now`, an id generator) would
  return a different value per render and show up as a params mismatch. rufee
  records the values peewee's render got and gives the same ones to the Rust
  render, so each default still runs once per row.

Both are counted: `iterators_replayed` per iterator peewee's render consumed,
`defaults_replayed` per default value handed to the Rust render.

**Use a rufee release newer than 0.2.3 for shadow mode.** Up to 0.2.3, shadow mode rendered
with Rust first, so a one-shot iterator other than insert rows (a
`Case(field, (... for ...))` in an `UPDATE` or `ORDER BY`, for example) was
empty by the time peewee rendered the executed query: the query failed
(`CASE ... END` with no `WHEN` is a syntax error) or silently lost data. In
0.2.1 and earlier, inserts with one-shot rows were lost too. `rust` mode was
not affected.

**Done when**, over a period that covers your whole traffic cycle (a week is a
reasonable default: it covers weekly jobs; include a month boundary if you have
monthly jobs):

- `mismatch` stayed at 0 (both `mismatch_sql` and `mismatch_params`);
- `errors` stayed at 0 and there were no `rufee: renderer error` warnings;
- `fallback` is low and explained (run with the `rufee` logger at DEBUG for a
  while: the `rufee: fallback` records name the query type, the reason and the
  call site);
- `shadow_peewee_ns / shadow_rust_ns` shows a speed-up worth the switch.

### Triaging a mismatch

1. Group warnings by `callsite` and `query_type`: one bad shape usually repeats
   on every request that reaches it.
2. Compare `rust_excerpt` and `peewee_excerpt` (or, with `log_sql` off,
   reproduce first and compare the two renders). Many mismatches are
   semantically equivalent (an extra pair of parentheses) but still bugs:
   rufee's contract is byte-identical output.
3. Reproduce without data. In a shell with the application's models:

   ```python
   import peewee
   import rufee

   opts = db.get_context_options()
   q = ...  # rebuild the query from the code at `callsite`
   print(rufee.Context(**opts).sql(q).query())
   print(peewee.Context(**opts).sql(q).query())
   ```

4. Report the query *shape* (models replaced by placeholders, no data) at
   <https://github.com/yoshonabee/rufee/issues>. Keep shadow mode on until a
   release with the fix is deployed and the mismatch stops.

## Phase 2: rust

Switch `RUFEE_MODE=rust`. Rust's output is now executed; anything it does not
support still falls back to peewee, so keep `RUFEE_FALLBACK` at its default
(`1`). Strict mode (`RUFEE_FALLBACK=0`) is for tests.

If you can, switch one group of processes first (a share of web workers, or one
kind of background job) and compare error rates before switching the rest.

Keep the counters and the WARNING logs in place: `mismatch` stops being
measured in `rust` mode, but `renderer error` warnings and `fallback` counts
still are. `rust_ns / rust` should land near the per-query `shadow_rust_ns /
shadow` measured in phase 1.

## Rolling back

- `RUFEE_MODE=off` and restart: rufee becomes a pure pass-through.
- Without a restart: `rufee.configure(mode="off")` (or `"shadow"`) in each
  process, e.g. from an admin endpoint or a signal handler.
- Removing the `context_class` assignment restores plain peewee completely.

## Upgrading peewee later

rufee reads peewee's private attributes and only enables itself on the peewee
minor it was built for (currently 4.5.x). On any other version it logs a
warning at import and becomes a pass-through, so a peewee upgrade can slow
rendering back down but cannot make it wrong.

To try a new peewee before rufee supports it, set `RUFEE_FORCE=1` together with
`RUFEE_MODE=shadow` in a test environment, and go back through phase 1.
