# Contributing

## Local setup

- Python 3.14+
- `uv` installed

```bash
make install-dev            # uv sync: the dev group and the caveats, drf, strawberry extras
```

`make check` needs the `caveats` extra (mypy imports `celpy`). The dev
tools are a PEP 735 dependency group, not a published extra; `mypy` and
`django-stubs` are the PyPI releases, with no fork pins.

## Commands

The tiers are specified in
[ARCHITECTURE.md § Test tiers](./docs/ARCHITECTURE.md#test-tiers). A change
runs the fix loop and tier 1, and tier 2 when it touches SQL generation,
transactions, locking or migrations. Tier 3 runs nightly and before a release.

```bash
# Fix loop and tier 1
make test-fast              # last failures first, stop at the first failure
make check                  # tier 1: ruff lint and format, mypy, pyright, then the SQLite
                            # suite in parallel, stopping at the first failure
make test                   # the tier 1 selection, serial, for debugging

# Tier 2: the PostgreSQL delta
make pg-up                  # prints: export REBAC_TEST_POSTGRES_URL=...; run that line
eval "$(make -s pg-up)"     # the same, exported in one step
make test-pg                # tests marked postgresql or pg_delta, slow excluded
REBAC_TEST_POSTGRES_BINDING=server make test-pg   # the same, parameters bound on the server, every
                            # statement prepared; CI runs tier 2 both ways
make pg-down                # remove the container

# Tier 3: before a release, never inside a change
make test-release           # every part below in sequence, then a pass/fail summary
make test-slow              # slow, on SQLite
make test-postgres          # the whole suite including slow, on PostgreSQL
make test-reference         # the full reference sweep
make test-schema-vendors    # Docker PostgreSQL 16 and MySQL 8.4 contracts
make test-random            # the tier 1 selection in random order, seed 137

# Focused runs, not a tier
uv run --no-sync pytest tests/test_compile_*.py # the compiler modules, default selection
make test-pg ARGS=tests/test_read_contract.py   # ARGS adds pytest arguments to any target
uv run --no-sync pytest -m slow --timeout=300 tests/test_x.py::test_y   # one slow test
uv run --no-sync pytest tests/test_reference_model.py -m reference_exhaustive \
    -n auto --dist load --timeout=300           # only the exhaustive shards

# The nightly Release workflow: tier 3 on GitHub
gh workflow run release.yml                     # start a run on main now
gh workflow run release.yml --ref <branch>      # or on another branch
gh run list --workflow release.yml --limit 5    # recent runs and their conclusions
gh run watch <run-id>                           # follow a run until it ends
gh run view <run-id>                            # the result of each job
gh run view <run-id> --log-failed               # the log of each failed step
```

- `make pg-up` needs Docker. It starts `postgres:16` as `rebac-test-pg` on a
  Docker-assigned port with the credentials CI uses, waits until it accepts
  connections and prints the export line; run again, it reuses the container
  and prints the same line. The data lives in memory and is gone after
  `make pg-down`.
- PostgreSQL targets run `PG_WORKERS` workers (default 4), not one per core:
  one server serves every worker's test database and is the bottleneck.
  Override with `make test-postgres PG_WORKERS=2`.
- The suite switches autovacuum off for the tables of its PostgreSQL test
  databases (`tests/conftest.py`). A test's rows are uncommitted or rolled
  back; autovacuum, due on a table after an earlier test's rows, visits it
  during a later test and records it as empty, and PostgreSQL then plans
  every read of it as if it were, whatever the test inserts. That, not
  unanalyzed tables, is what made a read run for most of an hour under 18
  workers: a table never vacuumed is estimated from its size. A test that
  needs statistics runs `ANALYZE` on the tables it filled, by name
  (`tests/test_scope_plans.py`); a database-wide `ANALYZE` records every
  other table as empty for the rest of the run.
- Any other disposable PostgreSQL works: point `REBAC_TEST_POSTGRES_URL` at a
  database whose role may create databases. Pytest-django adds worker-specific
  test database names. `tests.settings_postgres` fails if the URL is absent;
  it never uses SQLite.
- `REBAC_TEST_POSTGRES_BINDING` picks how psycopg binds parameters for
  `make test-pg`, `make test-postgres` and the benchmark: `client` (the
  default, Django's) or `server`, which sets Django's `server_side_binding`
  and `prepare_threshold = 0`. Under `server` PostgreSQL types each parameter
  from its context, so a parameter it cannot type fails the statement; that
  run tests that statements are valid and return the same rows and decisions.
  The URL cannot carry these options (Django reads typed values), and
  `tests.settings_postgres` refuses them there. `make test-pg-scale` runs
  under the default binding whatever the variable says: its frozen plan
  fingerprints are that binding's plans, and a parameter bound on the server
  shows its type in a plan's filter (`'1'::smallint` for `1`). The
  `schema_vendors` contracts start their own containers with each driver's
  default binding: they test schema ownership, upgrades and MySQL, and the
  PostgreSQL targets test parameter typing under both bindings.
- At `prepare_threshold = 0` psycopg prepares every statement on its first
  execution, and PostgreSQL refuses to prepare a statement of two commands
  ("cannot insert multiple commands into a prepared statement"). Django's
  schema editor sends some schema changes that way, adding a foreign key
  column to an existing table among them, as four migrations of the test app
  do; `tests/conftest.py` runs those statements unprepared.
- SQLite types no parameter, so tier 1 alone would not see one that
  PostgreSQL cannot type. `tests/conftest.py` reads every statement the suite
  sends, on any vendor, for one such shape, a parameter tested for NULL, and
  fails the test that sent one (the forms it reads are in
  `tests/test_untyped_parameter_check.py`). Any other untypable parameter is
  found by tier 2 under `REBAC_TEST_POSTGRES_BINDING=server`.
- The PostgreSQL targets need the driver: `uv sync --group postgres`
  (add the extras from `make install-dev` to keep them). The vendor contracts
  need Docker and both drivers: `uv sync --group postgres --group mysql`;
  `mysqlclient` builds against `libmysqlclient` (`brew install mysql-client`
  and `PKG_CONFIG_PATH` on macOS).
  Each target checks its prerequisites first and fails naming what is missing;
  none of them skips.
- Every test has a 10-second timeout, fixtures included. The targets that
  select `slow`, `reference_exhaustive` or `schema_vendors` pass
  `--timeout=300`; `make test-pg` passes `--timeout=60`, because the timeout
  counts each worker's test-database creation on PostgreSQL. An explicit `-m` replaces the default marker expression, so
  a `slow` test run by node id needs `-m slow` as well as the longer timeout.
- `make test-release` does not stop at a failing part. It prints each part's
  result and time and exits non-zero if any part failed; without
  `REBAC_TEST_POSTGRES_URL`, Docker or the drivers, the parts that need them
  fail. Tier 1 is not part of it: run `make check` as well.
- On GitHub each tier 3 part is its own job, and the reference sweep is split
  across six jobs by expression shape. `gh run view` lists every job with its
  result; a failed job's log names the failing tests.

## Test and lint policy

The three tiers, their budgets and the rules for placing a test are specified
in [ARCHITECTURE.md § Test tiers](./docs/ARCHITECTURE.md#test-tiers). In
practice:

- **While fixing:** run the tests you touched by node id, or `make test-fast`.
- **Before every commit and PR:** `make check`. It must stay under a minute
  locally. Development setup includes optional caveat, DRF, and Strawberry
  dependencies so their tests run too.
- **When the change touches SQL generation, transactions, locking or
  migrations:** also `make test-pg`.
- **Before a release, not before a commit:** `make test-release`, or read the
  nightly run on `main`.
- A new test that takes more than 2 seconds is marked `slow`, leaving a small
  representative case unmarked. A test that needs a particular vendor skips
  on the others; it never returns early.
- `make test` runs the tier 1 selection serially, for debugging.
  `make test-random` checks isolation under a reproducible random order.
- Default pytest configuration deselects `reference_exhaustive`, `slow` and
  `schema_vendors`. `scale` selects the PostgreSQL scale matrix
  (`make test-pg-scale`): it runs alone, never beside parallel workers, and the
  whole-suite selection excludes it.
  `reference_exhaustive` selects the complete reference sweep;
  `reference_shard` labels independently schedulable cases within it. Default runs
  retain every named regression, all one/two-leaf expressions and deterministic
  samples of larger trees. A default pass alone does not satisfy the release gate.
- Pytest-django owns worker database isolation (SQLite is in memory per process).
  File-backed database fixtures and generated files must use `tmp_path` or
  `tmp_path_factory`; restore registry changes and process-wide caches between
  tests. Disposable vendor Docker fixtures use unique container names and
  Docker-assigned host ports. Install the PostgreSQL/MySQL drivers and use
  `make test-schema-vendors` to exercise those contracts.
- SpiceDB conformance tests (planned; see ARCHITECTURE.md
  § SpiceDB conformance suite) will run with `pytest -m spicedb`. They start a
  pinned `spicedb serve-testing` container through Docker, or use
  `REBAC_TEST_SPICEDB_ENDPOINT`. Selecting the marker without either is an
  error, not a skip.
- Migrations under `tests/testapp/migrations/` are generated fixtures. We do not require import sorting or mutable-class-attribute lint rules there.
- Prefer regenerating test migrations when model shape changes, rather than hand-editing generated structures.

## Reference and semantics suites

The full reference sweep (`make test-reference`) is opt-in because it
crosses every expression tree through four leaves with the specified
actor/resource universes, contexts and instants. It uses `--dist load` to
distribute parametrized cases; `loadfile` would put the entire sweep on one
worker. [Commands](#commands) has the invocation for the exhaustive shards
alone.

Explicit `-m` overrides the default marker expression. The complete sweep must
run before release; do not reduce its universe or weaken assertions to shorten
it. Tests compare the compiled reads (`rebac.compile.read`) with the frozen
walker (`tests/reference_oracle.py`) and the independent reference model
(`tests/reference_model.py`), through `tests/reference_harness.py`. The
coverage matrix is in
[ARCHITECTURE.md](./docs/ARCHITECTURE.md#reference-and-semantics-suites).

Expression cases split into 32 shards per shape/universe/instant/context;
direct-tuple powersets split into 16 shards. Proposed timing budgets are a
60-second default reference gate, 120 seconds per full shard on one worker,
and 60 minutes for the full sweep on 16 workers. These are targets to measure,
not measured performance or permission to trim coverage.

The PostgreSQL targets select `tests.settings_postgres`. The `postgresql`
marker is a requirement label for transaction/concurrency cases, not an opt-in
replacement for running ordinary semantic and behavioral tests on PostgreSQL.

The vendor contract fixture owns ephemeral PostgreSQL 16/MySQL 8.4 containers and
removes them on exit. MySQL 8.4 remains an opt-in release gate, including identity codecs and
unsigned integer bounds. PostgreSQL CI does not replace this gate.

Tier 3 (`make test-release`) is the `slow` tests, the whole suite on
PostgreSQL, the full reference sweep, the
vendor contracts, and a randomized default parallel run with seed 137. Run it
before a release, not before a commit. Record actual measurements for SQL shape and size,
statement counts and compile time per scope. Written assertions are not results.

## CI matrix

Python 3.14 and Django 6.1, in three workflows:

- **CI** (`.github/workflows/ci.yml`) runs on pushes to `main`, on version
  tags and on pull requests, as parallel jobs. `tier 1` runs
  `make check`: tier 1, and the check branch protection requires.
  `postgres-delta` runs `make test-pg` against a `postgres:16` service
  container, once per `REBAC_TEST_POSTGRES_BINDING` (`client`, `server`): tier 2,
  reported as two checks, `postgres-delta (client binding)` and
  `postgres-delta (server binding)`. The single check `postgres-delta` of 0.37
  and earlier no longer reports: branch protection on a fork that requires it
  waits for it and blocks merging, so require the two new names instead (or
  `tier 1` alone, as this repository does). These run on CPython 3.14.9, whose
  SQLite is 3.53. `tier 1, SQLite 3.54` runs `make check` on CPython 3.14.10,
  whose SQLite counts the copies of a common table expression and has wide
  statements written another way (`docs/ARCHITECTURE.md`, Known limits).
- **Release** (`.github/workflows/release.yml`) runs tier 3 nightly on `main`
  at 03:17 UTC and on demand, one job per part: `slow` on SQLite, the whole
  suite on PostgreSQL 16 under each binding (`whole suite (PostgreSQL 16, client
  binding)` and `… server binding)`), the reference
  sweep as six jobs split by expression shape, the Docker PostgreSQL/MySQL
  vendor contracts, and the random-order run. Its result on `main` is the
  release evidence; [Commands](#commands) shows how to start and read it with
  `gh`.
- **CI** runs once per change, in its pull request: `main` requires the `tier 1`
  check and branches up to date before merging, so the tree a pull request
  tested is the tree that lands. Pushes to `main` and tags run no CI; run it by
  hand (`gh workflow run ci.yml`) for a commit that lands without a pull
  request.
- **Publish to PyPI** runs when a `v*` tag is pushed. It reads the `tier 1` job
  of the CI run of the pull request merged as the tagged commit, and publishes
  when it passed. It reads that job's result, because the conclusion of the CI
  run also covers `postgres-delta`; neither tier 2 nor Release holds a tag back.
  A tag on a commit no pull request was merged as is not published. It does not
  run the tests again: it verifies that the tag, `pyproject.toml` and the
  installed package agree, builds, checks and uploads. Run it by hand with a tag
  to publish again.

A SpiceDB conformance job (`-m spicedb` against a pinned `serve-testing`
container) is planned.

## Commit hygiene

- Keep changes focused and atomic.
- Add/update tests for behavior changes.
