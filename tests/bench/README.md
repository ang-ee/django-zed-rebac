# The policy benchmark

A real project's policy, run over generated data of any size. It answers what a permission costs once there is
data behind it, which a project's own test fixtures cannot: they are a few rows, and a policy's cost in planning
and in execution only shows against millions.

## How it works

1. **Export.** Inside the project, `rebac.skeleton.export("out")` writes `policy.zed` (the effective policy) and
   `skeleton.json`: for every model the policy touches, its table and key, its relations to the other such models
   and every column a backing or its filters read. No row is read.
2. **Stand-ins.** `tests.benchapp` rebuilds one model per skeleton entry, with the original's table and relation
   names, so the policy resolves against them exactly as against the originals.
3. **Data.** `tests.bench.data` fills every table with one `INSERT … SELECT` from the row number, and writes
   relationship rows for every stored relation: background grants for a share of the objects, and the grants of
   a fixed cast of users.
4. **Reads.** A policy's `profile.py` holds the reads an application makes (a page of threads, one message with
   everything a reader shows, a bounded check), each loading its relations as scoped prefetches.

`policies/angee/` is the export of [ang-ee/angee-django](https://github.com/ang-ee/angee-django) at the commit
named in its `skeleton.json`: 147 definitions over 142 models. A message's read permission reaches 125 relations.

## Running it

```sh
make bench-smoke                         # tiny, in-memory SQLite, every scenario; fails if a result differs

export DJANGO_SETTINGS_MODULE=tests.settings_bench
export REBAC_TEST_POSTGRES_URL=postgresql://user:password@host:5432/bench    # an empty database
python -m tests.bench.run build --size medium
python -m tests.bench.run read --size medium --actor heavy,light,admin --mechanism today,all --explain
python -m tests.bench.run census --size medium
```

| Size | Unit | Model rows | Relationship rows | Build, PostgreSQL 17 |
|---|---|---|---|---|
| `tiny` | 4 | 1,100 | 600 | under a second |
| `small` | 40 | 7,900 | 4,800 | 1 s |
| `medium` | 2,000 | 383,000 | 231,000 | 6 s |
| `large` | 80,000 | 15.3 million | 5.6 million | 3.7 minutes, 4.3 GB |

`--size` also takes a unit count. Environment: `REBAC_BENCH_STORAGE` (`registry`, the default, or
`denormalized`), `REBAC_BENCH_JIT=on` (PostgreSQL's JIT is off otherwise), `REBAC_BENCH_TIMEOUT=120s` (a read past
it is reported, not waited for), `REBAC_BENCH_POLICY` (the export to use), `REBAC_TEST_POSTGRES_BINDING=server`
(parameters bound on the server and every statement prepared, as `tests/settings_postgres.py` describes).

`read --uncommitted` runs each read inside a transaction that has written one relationship and not committed
it, which is how a test that seeds grants in its own transaction reads: the library then keeps no decision and
reads the actor's profile at every compile.

`read` prints one line per scenario, actor and mechanism: rows read, statements, their SQL size, the wall time
(median of `--repeats`), and with `--explain` on PostgreSQL the planning time, the execution time and the
planner's memory, summed over the statements. A mechanism is a named set of settings (`today`, `structural`,
`reach`, `even`, `even-reach`, `check-scope`, `rows`, `named`, `keys`, `keys-reach`, `walk`, `trusted`, `noprofile`, `all`); a line ends in `DIFFERS` if it read something else than
the first mechanism did. `plain` is `REBAC_ENABLED = False`: Django's own queries, with every row
readable, as the floor the others can be compared with.

`reach` enables `REBAC_CONSTANT_ARM_REACH`: fixed-target no answers fold granting constant arrows;
qualifying yes answers select a live union arm. `all` includes `reach`, and the smoke comparison runs
`today,keys,keys-reach,reach,even,even-reach,all`. The `keys` setting uses live key lookups
for eligible scopes and keeps the compiled statement for the others. `keys-reach` also enables
reach, even facts and the row-scope check.
Smoke pairs each candidate with `today` on every stored resource model, every non-field permission
and all four readers. It reports builds, hits and whether interleaved steps reused kept statements.
Compare unchanged data: a stale reach no can make a read narrower within an evaluator
scope after a change, never wider than the ordinary read.

`check-scope` enables `REBAC_CHECK_ROW_SCOPE`, reach and even facts. Compare it with `even-reach`
to isolate the new single-check mechanism; every other cell explicitly resets the new switch off.
Both policy profiles provide `point_held` and `point_denied`: each returns the complete result of a
first and repeated backend check **inside one evaluator scope**, including conditional parameters
and reason, or a named depth error. A missing held/denied sample is reported as `unavailable`.
Use administrator and member actors (for example `--actor admin,light`) and both storage layouts.
The fixture lookup is warmed before statement capture; it is not a measured point decision.

The JSON includes each point call's statement count, SQL bytes and wall time, as well as totals.
Phases distinguish profile, own witness, inherited preparation, reach questions, scope attempt,
ordinary LOWER, UPPER, depth and other data work. `--explain` adds planning, execution and planner
memory per call and phase on PostgreSQL; it executes captured SQL again and is a separate sample.
The former `witness` phase is now split into `own_witness` and `inherited`.
Planner memory is summed, not peak process memory. Warm-template repeats are separate from the
within-scope repeat: `--repeats` opens a new evaluator for each scenario invocation. Include
`--uncommitted` and denied cells, whose recovery can cost more than the ordinary check. These new
cells have not been benchmarked by the implementation pass.

## The cast

| User | Holds |
|---|---|
| `admin` | Membership of every role the policy names as a constant |
| `heavy` | Direct grants on up to 25,000 rows of each main type |
| `teams` | Membership of 200 groups that hold grants on the main types |
| `light` | One group and five direct grants per main type |
| `author` | The grant on up to 100,000 rows of each one-grant-per-row relation, nothing else |
| `sparse` | Three grants, at the end of each main type's id range |
| `outsider` | Nothing |

Every other user is background: in two groups, with grants on a share of the objects.

## What it does not model

- The layer above the ORM: how a GraphQL document becomes queries, and mutations.
- Real distributions. Keys are a hash of the row number, so the data has no skew beyond what the cast and the
  profile put there. A project can calibrate a profile from counts of its own database (rows per table, grants
  per user, group sizes) without exporting a row.
- Writes: the relationship table is filled directly, once.

## Adding a policy

Export it, put the two files under `policies/<name>/` with an empty `__init__.py`, and write `profile.py` beside
them: `ROWS` (rows per unit for the models that matter), the names the generator needs (`MAIN_TYPES`,
`ONE_PER_ROW`, `TEXTS`, `COMMONLY_TRUE`, `INERT`, `FOREIGN_KEYS` for locality) and `SCENARIOS`. Then
`REBAC_BENCH_POLICY=<name>`.

## Compiled-read cost

The parent-read scenarios run the scoped manager: `parent_list` and
`parent_count` select children of one parent; `parent_prefetch` loads children
for twenty parents with an explicit actor-scoped prefetch. `root_list` and
`root_count` are unfiltered controls. Synthetic generic widths 4/16 and nested
widths 4/16, and the exported message parts, share these operations. Parent
identities are prepared outside measurement; every prefetch receives fresh
instances. Both cold and warm operation totals, statement counts and each
statement's planning/execution times are retained.
The Django ContentType cache is cleared before forking operation workers, so
fixture construction does not warm only the first cell's metadata lookups.

```sh
make bench-cost ARGS='--parent-matrix --pg18 postgresql://postgres:rebac-bench@127.0.0.1:32792/postgres --output /tmp/rebac-050/parent-reads'

# One small cell through the same matrix runner.
make bench-cost ARGS='--parent-matrix --pg18 postgresql://postgres:rebac-bench@127.0.0.1:32792/postgres --policies angee --sizes small --layouts denormalized --bindings client --output /tmp/rebac-050/parent-read-smoke'
```

The default matrix covers both policies (`synthetic,angee`), sizes
(`small,medium`), layouts (`denormalized,registry`) and bindings (`client,server`):
sixteen cells, run sequentially with one operation worker. It builds once per
policy/size/layout, then measures each binding against the same data. The
`--policies`, `--sizes`, `--layouts` and `--bindings` options select cells in the
given order. It creates and drops only its own `bench_l51_*` databases on the
supplied existing server. Results live under `policy/size/layout/binding/`.

The matrix uses `--operation-plans`: after the cold and warm operations, it
explains each cold statement three times on that operation's connection and
sums the median planning and execution times. These are separate observations
from the wall-clock totals. This mode retains the connection's prepared
statements; it does not perform the isolated thirteen-execution steady-state
replay of the ordinary cost mode. A failed explanation is reported, and the
captured/explained counts show whether the plan totals are complete.

`cost` uses these same stand-ins and data generator. It measures every managed
type declaring `read`, with the `light` actor by default, outside an evaluator
scope: the base manager filtered by `queryset_filter(read)` (ordered identities,
LIMIT 20), its `count()`, `held_many(actions=("read",))` over exactly 50 distinct
ids, and a point check on the first id. Missing ids are intentional when a
table has fewer than 50 rows; the public API's fallback statements are captured
too. `--types` and `--operations` narrow a diagnostic or a failed-cell rerun.
Cost datasets default to `--minimum-read-rows 50` for each populated guarded
type; the empty setting still removes generic children. A separate `build`
must receive the same option, or use `cost --minimum-read-rows 0` for a legacy
dataset. The floor does not affect the synthetic guarded types (already larger).

```sh
REBAC_BENCH_POLICY=synthetic REBAC_BENCH_STORAGE=denormalized \
  make bench-cost ARGS='--build --size small --presence sparse --output /tmp/cost-small'

# Existing PostgreSQL servers; every created database is new and named bench_*.
# Supply URLs of servers you have permission to create benchmark databases on.
make bench-cost ARGS='--matrix --pg16 postgresql://user@host16/postgres --pg18 postgresql://user@host18/postgres --sizes small,medium --output /tmp/cost-matrix'
```

`--build` requires an empty database. SQLite is in-memory and therefore needs
`--build` on each invocation. The matrix builds each dataset once, measures
client then server binding against unchanged data, and drops only its own
databases. It neither starts servers nor installs dependencies. Failures and
timeouts remain observations, with planning-only EXPLAIN attempted when an
execution fails. A cell's exit code, command, environment and log are retained.
The default per-operation bound is 60 seconds; `--operation-timeout` changes
it, and `REBAC_BENCH_TIMEOUT` bounds each PostgreSQL statement. `--jobs` defaults
to 1 (uncontended); 2–4 bounds a larger sweep, with contention explicitly
recorded in the metadata. Do not compare different concurrency settings as if
they were the same experiment.
The 50-missing-id fallback in empty tables has its own
`--empty-held-timeout` (8 seconds), reported as a censored observation when hit.
Fixture loading has a separate 120-second statement limit.
`--resume` skips completed matrix cells. `--focused-medium` keeps every small
public-policy cell, restricts medium to generic-16/24, same-shape-30, nested and control
synthetics on PostgreSQL 18 with sparse/full data, and restricts private-policy
cells to PostgreSQL 18, small, sparse/full. It also keeps SQLite at small size.

Supply only `--pg18` or `--pg16` to use one existing server. `--postgres-only`
omits the SQLite sweep. `--bindings client` and `--bindings server` select a
matrix binding; run the focused medium client matrix first when time is limited,
then the server matrix with the same output directory. Each invocation rebuilds
the deterministic fixture in a new disposable database. Add `--resume` when
repeating an invocation to retain its completed cells.

`policies/synthetic/` generates its skeleton and Zed in memory, deterministically:

- `cost/generic_4`, `_8`, `_16`, `_24`: one GFK, a direct viewer arm and an
  arrow per declared target. Each target has five one/two-hop arms through its
  own team's relations; only the recursive group-membership set is shared.
- `cost/nested_N`: follows that child and a recursive two-hop ancestor path.
- `cost/same_shape_30`: 30 stored relations, each `auth/user | auth/group#member`.
- `cost/control`: a direct viewer permission, with zero generic/arrow arms.

The synthetic `small` size has 800 child rows per width and 400 rows per target;
`medium` has 40,000 and 20,000. `--presence empty|sparse|full` applies to `build`
and `cost`: empty removes GFK-owner rows (and required dependants), sparse uses
the first two populated target types, full uses every populated target type.
Sparse/full populate optional generic columns on every child row. Target
tables remain populated in empty mode. Existing `build`/`read` behaviour is
unchanged when the knob is omitted. Actual row plans and content-type counts
are recorded in `metadata.json`, so an export with missing target rows is not
mislabelled as all declared types present.

Measurements are JSON in the required `--output` directory, never policy files:

- Each cold operation runs in a fresh fork of the setup-only parent; no
  permission read runs in that parent. The warm call reuses that child's
  process caches. Python time is wall time minus `cursor.execute` time,
  including dispatch and result decoding: an explicit upper bound on compile
  time, also split at each statement boundary. Connection startup is excluded.
- Statement-cache hits/misses are **null**, with a reason. The documented REBAC
  API has no counter surface, and this command does not import private compiler
  names. Cold/warm timing is evidence of reuse, not an invented hit count.
- Per SQL statement: characters, SELECT tokens, conversion CASE spans and their
  character share, correlated registry scalar spans and their share, relationship
  scans, and a hash. Shares overlap when a scalar probe is inside a guard;
  emitted SELECTs are not SQLite's expanded reference count. `--save-sql` retains
  the bound-parameter SQL text for diagnostics.
- PostgreSQL: a first execution on a new connection, three steady executions
  after ten executions for server binding, and medians of three EXPLAIN ANALYZE
  SUMMARY samples. Client binding uses one first and three steady executions.
  Client binding uses raw EXPLAIN; server binding uses EXPLAIN EXECUTE of the
  actual prepared statement. `pg_prepared_statements` custom/generic counters after
  executions 1, 10 and 13 show the real plan choice; preparing does not imply a
  generic plan. Replay keeps the original SQL and parameters. `--save-plans`
  also retains the plan nodes from those same EXPLAIN samples, including actual
  rows and loops, for a focused regression diagnosis; no extra query is run.
- SQLite: compile metrics up to the first permission statement, plus actual
  execution of each synthetic nested list for the reference-limit diagnostic.
  Cheap metadata/point-type preparation still executes. Report the SQLite
  version: 3.53 and 3.54 assemble these scopes differently.
  `--execute-sqlite` instead executes the cold and warm public API reads for
  every selected type and operation, recording their results and wall times.
  This is opt-in because broad recursive policies can be expensive on SQLite;
  narrow a run with `--types`. These timings are API wall times, not PostgreSQL's
  steady SQL replay estimates.

The matrix includes `synthetic` and the existing `angee` export. If
`REBAC_BENCH_PRIVATE_POLICY=/absolute/export/directory` is set, it also measures
that skeleton. Its commands, logs and results are confined to
`/tmp/rebac-050/private/`; no export is copied into the repository. An optional
`profile.py` beside the skeleton supplies distributions; otherwise the existing
generator uses one row per size unit, per model, with the standard cast. For a
single private cell set `REBAC_BENCH_POLICY` to the same absolute directory and
choose an output directory under `/tmp/rebac-050/private/`.
