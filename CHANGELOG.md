# Changelog

## 0.2.3

Counters and logs that tell rufee bugs apart from invalid queries.
**Monitoring change**: `stats.errors` and `stats.fallback` no longer include
queries peewee rejects too; those are counted in the new `stats.rejected`.

- **`stats.errors` now counts only Rust bugs.** It is incremented only when
  Rust raised and peewee then rendered the same query fine, which is exactly
  when `rufee: renderer error` is logged. Before, it also counted queries
  peewee rejects too (`FOR UPDATE` on sqlite, an empty `insert_many([])`), so a
  non-zero value did not mean a rufee bug. **Dashboards or alerts on `errors`
  will see lower values.**
- **New counter `stats.rejected`**: Rust declined or raised and peewee raised
  too, so the query is invalid with or without rufee. These queries are no
  longer counted in `fallback` (nothing was rendered) or `errors`. peewee
  swallows its own "no rows to insert" error when an empty insert is executed,
  so this counter is the only trace of those.
- **Fix: fallbacks were no longer logged.** 0.2.2 dropped the DEBUG record for
  queries Rust declines. Every fallback, including rejected queries, is logged
  again at DEBUG, now with a fixed message, `rufee: fallback`, and
  `query_type`, `reason` and `callsite` in `record.rufee`. The call site is
  only computed when DEBUG is enabled for the `rufee` logger. This replaces the
  0.2.1 messages `rufee: fallback for ...` and `rufee: renderer raised ...`.
- `scripts/run_peewee_tests.py` reports `errors` and `rejected`.

## 0.2.2

Shadow mode fixes for inserts, more counters for rollouts, and Postgres.
**Upgrade before running shadow mode**: in 0.2.1 and earlier, shadow mode lost
inserts with one-shot rows (see below). `rust` and `off` modes were not
affected.

- **More counters in `rufee.stats`** (all in `snapshot()`, all cleared by
  `reset()`):
  - `mismatch_sql` / `mismatch_params` split `mismatch` by what differed.
  - `shadow_rust_ns` / `shadow_peewee_ns`: time each renderer spent on the
    queries counted in `shadow`; their ratio is the speed-up on the
    application's own queries. `rust_ns` / `fallback_ns`: render time of the
    queries counted in `rust` and `fallback`.
  - `inserts_materialized` / `defaults_replayed`: how often shadow mode's
    insert handling (below) was used.
- **Fix (shadow mode): inserts with one-shot rows were lost.**
  `insert_many(generator)`, `insert_many(zip(...), fields=...)` and
  `Model.bulk_create` hand the query an iterator; the Rust render consumed it
  and the executed peewee render saw no rows, so peewee raised "no rows to
  insert" or wrote nothing. Shadow mode now turns such rows into a list before
  rendering. `rust` mode was not affected and is unchanged.
- **Fix (shadow mode): callable insert defaults reported as mismatches.** Each
  render called the default (`uuid4`, `datetime.now`, ...) again and got a
  different value. The Rust render now records the values and the reference
  render replays them, per column, through an override on the query instance
  (never on the shared `model._meta.defaults`). Each default runs once per row,
  as without rufee.
- Running peewee's whole sqlite suite in forced shadow mode now passes 100%
  with no mismatches (was 12 failures and 2 mismatches).
- Postgres is a tested backend: peewee's suite runs on Postgres 17 through
  psycopg2 and psycopg 3 in CI, strict 100%.
- `playhouse.postgres_ext` renders in Rust: `JsonLookup` (`data['a']['b']`),
  `JsonPath` (`data.path(...)`), `ObjectSlice` (array indexes and slices) and
  `ArrayValue` (array comparisons and `contains*`). They used to fall back to
  peewee.
- The dev extras add `psycopg2-binary`, `psycopg[binary]` and `apsw`, so the
  sqlite lane also runs peewee's APSW tests.

## 0.2.1

Observability for shadow-mode rollouts. Rendering is unchanged.

- Shadow mismatches are logged with a fixed message, `rufee: shadow mismatch`,
  and their details in `record.rufee`: query class, the application call site
  (first frame outside peewee / playhouse / rufee), and either both full SQL
  strings with an excerpt around the first difference, or the position, count
  and type of the first differing parameter. **Parameter values are no longer
  logged**; 0.2.0 printed both parameter lists.
- `RUFEE_LOG_SQL=0` / `rufee.configure(log_sql=False)` leaves the SQL strings
  out of mismatch logs too. They normally hold placeholders, not values, but an
  application that inlines values, or a Rust bug that does, puts them there.
- A Rust error on a query peewee renders fine is logged at WARNING as
  `rufee: renderer error` (query class, call site, exception). It was DEBUG
  only. Errors peewee raises too stay at DEBUG.
- `rufee.stats.snapshot()` returns all counters in one read.
- New [`docs/migration-guide.md`](docs/migration-guide.md): shadow → rust
  rollout, what rufee logs and counts, exporting the counters, mismatch triage,
  rollback.
- Python 3.14 is tested in CI and listed in the classifiers (the `abi3-py311`
  wheels already loaded on it).

## 0.2.0

**Targets peewee 4.5.3. peewee 3.x is no longer supported**; stay on rufee
0.1.0 for peewee 3.17. The version gate turns rufee into a pass-through on any
peewee other than 4.5.x.

Renders peewee 4.5.3's whole test-suite byte-identically on sqlite and MySQL 8
with fallback off, including peewee's asyncio tests.

Rendering changes, matching peewee 4:

- `State(scope, parentheses, settings)` constructor and the read-only
  `Insert._query_type` property.
- `Ordering`: `COLLATE` before the direction.
- Window names, entity names: quoted and escaped per part at render time.
- `value_literals` escapes `'` as `''`.
- Compound selects: member styles (flat / parenthesised / `SELECT * FROM (...)`),
  `CSQ_PARENTHESES_GROUPED`, alias scoping for correlated compound subqueries,
  `EXISTS(compound)`.
- Sub-selects keep their parentheses in function and `CASE` arguments, in
  `UPDATE ... SET` values and `ON CONFLICT` updates; default `Model.select()`
  used as a source keeps its columns; `IN (VALUES ...)`.
- `FOR UPDATE` as a `ForUpdate` node, including `SKIP LOCKED`.
- MySQL string concatenation as `CONCAT(a, b)` (`use_concat_function`).
- Empty inserts backfill python-side defaults; `Table.insert(select)` without
  columns; unbound on-conflict inserts raise peewee's `InterfaceError`.
- JSON path nodes (`peewee.JSONPath`, playhouse `JSONPath` / `JSONBPath`).

Other:

- Works with `playhouse.pwasyncio` async databases with no extra code
  (`context_class = rufee.Context`); covered by tests.
- Test harness: `--baseline` mode, known-failure lists that fail the run when a
  listed test starts passing, faster local MySQL container.

## 0.1.0

First release: renders peewee 3.17.9's test-suite byte-identically.
