# The policy benchmark

A real project's policy, run over generated data of any size. It answers what a permission costs once there is
data behind it, which a project's own test fixtures cannot: they are a few rows, and a policy's cost in planning
and in execution only shows against millions.

## How it works

1. **Export.** Inside the project, `rebac.skeleton.export("out")` writes `policy.zed` (the effective policy) and
   `skeleton.json`: for every model the policy touches, its table and key, its relations to the other such models
   and the columns a backing's filters read. No row is read.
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
`reach`, `even`, `even-reach`, `check-scope`, `rows`, `named`, `walk`, `trusted`, `noprofile`, `all`); a line ends in `DIFFERS` if it read something else than
the first mechanism did. `plain` is `REBAC_ENABLED = False`: Django's own queries, with every row
readable, as the floor the others can be compared with.

`reach` enables `REBAC_CONSTANT_ARM_REACH`: fixed-target no answers fold granting constant arrows;
qualifying yes answers select a live union arm. `all` includes `reach`, and the smoke comparison runs
`today,reach,even,even-reach,all`. Compare unchanged data: a stale reach no can make a read narrower within an evaluator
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
