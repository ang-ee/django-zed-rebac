# Contributing

## Local setup

Use Python 3.14, `uv`, and the dependencies installed by `make install-dev`
(the dev group, PostgreSQL driver, and caveats, DRF and Strawberry extras).
The executable specification lives in `spec/`, with its own Django app and
pytest configuration. It observes public APIs and compares permission semantics
with SpiceDB; it imports no legacy tests or library implementation as an oracle.

The suite needs the pinned SpiceDB `serve-testing` server. With Docker available:

```bash
eval "$(make -s spicedb-up)"
```

This reads the image digest from `spec/surfaces/spicedb.py`, starts or reuses the
matching container, waits for readiness and exports the endpoint. If the server
is already supplied, use it directly:

```bash
export REBAC_TEST_SPICEDB_ENDPOINT=127.0.0.1:50051
```

An unavailable oracle fails the run. Tests never start containers themselves or
substitute a library oracle. The retained schema-vendor fixtures are separate:
they own disposable PostgreSQL 16 and MySQL 8.4 containers and remove them on exit.

## Commands and tiers

[ARCHITECTURE.md § Test tiers](./docs/ARCHITECTURE.md#test-tiers) is the contract.
Keep fix loops focused; run local verification once when they are green.

```bash
# Focused development (the dev profile is the default).
make spec ARGS='spec/test_write_gates.py::test_reverse_add_uses_pin'
make test-fast                         # --lf --ff -x; last failures first
make test                              # the specification, serial, for debugging

# Local change verification: quality, then all SQLite/dev tests, two stores.
make check

# Full PostgreSQL/dev verification for SQL, transaction, locking or migration changes.
eval "$(make -s pg-up)"                 # disposable PostgreSQL 16; exports its URL
make test-pg
REBAC_TEST_POSTGRES_BINDING=server make test-pg
make pg-down

# Reproduce one CI shard with the pr profile and its exact dimensions.
make spec-ci SPEC_CONFIG=postgres-server SPEC_SHARD=2 SPEC_PROFILE=pr

# Nightly / release verification; only on request, never inside a fix loop.
make test-release

# Retained checks can also run separately.
make test-pg-scale                      # serial PostgreSQL cost and plan measurements
make bench-smoke bench-scope
make test-schema-vendors               # Docker and both database drivers required
make test-typing
```

`make check` runs Ruff lint/format checks, strict mypy, Pyright and manager typing
checks before the complete SQLite specification. Allow minutes, not a sub-minute
budget: the original cutover measured about three minutes with fewer cases; the
current suite collects about 410. `make test-pg` runs the entire specification,
including slow tests, rather than a hand-picked vendor selection. The old
reference sweep, compiler-unit and behavioural suites are retired.

Every specification test names IDs from `spec/contracts.toml`. Unknown or missing
IDs fail collection. For 0.42.0, P1 entries without a test are listed but do not
fail the run. Named coverage is not evidence that a test passed. Add public API
observations for new contracts; keep library internals out of scenarios and
oracles, and do not weaken assertions to fit a timing budget.

Hypothesis profiles and per-test timeouts are defined in `spec/conftest.py`:

| Profile | Examples | Per-test timeout | Examples retained |
|---|---:|---:|---|
| `dev` | 8 | 900 seconds | yes |
| `pr` | 64 | 1,800 seconds | no; derandomized |
| `nightly` | 512 | 14,400 seconds | yes |

Slow tests remain selected. The 16-level caveat diamond compares with SpiceDB in
every profile; the 22-level oracle comparison runs only in `nightly`. Both
library-side residual-budget assertions run in every profile. Generation and
shrinking remain enabled. Pytest order is randomized with `SPEC_SEED` (137
locally; the run ID in CI). `SPEC_WORKERS` defaults to 3 and accepts 1–4.

## PostgreSQL and run-level dimensions

Any disposable PostgreSQL server works if its role may create test databases.
For example, to use an existing local server:

```bash
export REBAC_TEST_POSTGRES_URL=postgresql://postgres:rebac-test@127.0.0.1:5432/rebac_test
export REBAC_SPEC_SECOND_POSTGRES_NAME=rebac_test_two
REBAC_SPEC_LAYOUT=registry REBAC_SPEC_SCOPE=none make test-pg
```

Pytest-django adds test prefixes and worker suffixes; split runs also add a
configuration/shard suffix. The second store is a real database, never a mirror.
PostgreSQL configurations fail if the URL or driver is missing. `make pg-up`
provides PostgreSQL 16 on a Docker-assigned port with disposable in-memory data;
`make pg-down` removes it. CI uses PostgreSQL 16. Scale baselines must be assessed
on their supported server version; local PostgreSQL 18.6 timing failures do not
qualify the PostgreSQL 16 release gate.

Configuration is set once per process, never parametrized by individual tests
unless it is the subject of the test:

| Environment | Choices / default |
|---|---|
| `REBAC_SPEC_PROFILE` | `dev` (default), `pr`, `nightly`; used by `make spec` |
| `REBAC_SPEC_VENDOR` | `sqlite`, `postgresql`; inferred from the URL if unset |
| `REBAC_TEST_POSTGRES_BINDING` | `client` (default), `server` (prepare threshold 0) |
| `REBAC_SPEC_LAYOUT` | `denormalized` (default), `registry` |
| `REBAC_SPEC_MECHANISMS` | `default`, `on`, `off`, or one read-switch name |
| `REBAC_SPEC_SCOPE` | `none` (default), `request` |
| `REBAC_SPEC_SECOND_DATABASE` | `none` (default), `same`, `other` |

Use `REBAC_SPEC_VENDOR=sqlite` explicitly when a PostgreSQL URL is exported but
SQLite should be primary. With `other`, the second database uses the other vendor;
with `none`, marked second-database tests are deselected. `make check` fixes
SQLite/dev/request/same; `make test-pg` fixes PostgreSQL/dev/same. `make spec-ci`
uses `SPEC_PROFILE` and the selected matrix configuration, overriding dimension
variables. The run header prints the effective dimensions and read settings.

Server binding tests parameter inference with real PostgreSQL statements. The
specification disables JIT in connection options. `make test-pg-scale` always
uses client binding and runs alone so other workers do not distort its plans or
memory measurements. Retained vendor contracts use each driver's default binding.
They require `psycopg` and `mysqlclient`; the latter needs MySQL client development
libraries when built. Install the `postgres` and `mysql` dependency groups for
those contracts. No verification target installs dependencies automatically.

## CI and timing weights

`ci.yml` runs quality and the reusable `spec.yml` matrix for pull requests and
manual dispatches. Quality includes pinned actionlint 1.7.12, `uv lock --check`,
Ruff, mypy, Pyright and typing tests. The single required check is **`tier 1`**:
it requires quality and every specification shard to pass, including PostgreSQL.
Every quality/specification job starts the pinned SpiceDB image by digest.

| PR configuration | Shards | Selection |
|---|---:|---|
| Python 3.14.9, SQLite | 4 | full suite; denormalized, defaults, request scope, same-vendor second store |
| PostgreSQL 16, server binding | 8 | full suite; denormalized, mechanisms on, request scope, SQLite second store |
| PostgreSQL 16, client binding | 8 | full suite; registry, defaults, no evaluator scope, PostgreSQL second store |
| Python 3.14.10, SQLite 3.54 | 4 | semantic modules explicitly listed in `run-spec.py` |

Each shard has three workers, an 11-minute command budget and a 12-minute job
limit. PostgreSQL full `pr` runs measured 21–24 minutes on four local workers;
eight shards provide more headroom than four. A single test cannot be split.
The passing 12-minute budget still needs green GitHub measurements, including
setup time; an enforced timeout alone does not establish that budget.

The split input remains `.github/workflows/spec-durations.json`, seeded from an
earlier SQLite/dev run. Never change it during a matrix. CI uploads separate
per-test timings and `*-wall.json` summaries as `spec-pr-<configuration>-<shard>`
artifacts. Refresh the committed weights after a **complete green PR CI run**:

```bash
gh run view <run-id> --json conclusion,headSha   # confirm success and the tested commit
timings_dir=$(mktemp -d)
gh run download <run-id> --pattern 'spec-pr-*' --dir "$timings_dir"
uv run --no-sync python - "$timings_dir" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

matrix = json.loads(subprocess.check_output([
    sys.executable, '.github/workflows/run-spec.py', 'matrix', '--profile', 'pr',
], text=True))['include']
expected = {(row['configuration'], row['shard']) for row in matrix}
seen, durations = set(), {}
for wall in sorted(Path(sys.argv[1]).rglob('*-wall.json')):
    result = json.loads(wall.read_text())
    assert result['profile'] == 'pr' and result['exit_code'] == 0, wall
    key = (result['configuration'], result['shard'])
    assert key not in seen, key
    seen.add(key)
    timings = wall.with_name(wall.name.removesuffix('-wall.json') + '.json')
    for nodeid, seconds in json.loads(timings.read_text()).items():
        durations[nodeid] = max(durations.get(nodeid, 0), seconds)
assert seen == expected, (seen, expected)
assert durations, 'No per-test timings'
Path('.github/workflows/spec-durations.json').write_text(
    json.dumps(durations, sort_keys=True, indent=2, ensure_ascii=False) + '\n'
)
PY
```

The shared weight for each node is its maximum measured duration across the
configurations. Review the diff, then rerun PR CI with those weights; accept them
only after checking every shard's wall time. The runner uses pytest-split's
`least_duration` algorithm independently of random test ordering. Local timing
capture uses `make spec ARGS='--spec-durations-output=/tmp/spec-timings.json'`.

For local workflow validation, install the same actionlint version outside the
checkout (Go is required), then validate workflows and the dependency lock.
Install ShellCheck too to match actionlint's shell checks on Ubuntu runners:

```bash
actionlint_dir=$(mktemp -d)
GOBIN="$actionlint_dir" go install github.com/rhysd/actionlint/cmd/actionlint@v1.7.12
"$actionlint_dir/actionlint"
uv lock --check
```

## Nightly verification and publishing the first release

`release.yml` runs at 03:17 UTC on the default branch and on dispatch. It uses the
`nightly` profile for the four PR configurations plus mechanisms off and each of
the seven read switches alone on PostgreSQL server binding. It also runs retained
scale, benchmark, schema-vendor and typing jobs. Nightly shards have a six-hour
ceiling; retained jobs have 90 minutes. Hypothesis examples are cached and failure
artifacts retain counterexamples. Failure opens or updates one **Nightly failure**
issue; success closes it. A cancelled run leaves the issue unchanged.

After merging the release PR, **dispatch `release.yml` on `main` immediately**:

```bash
gh workflow run release.yml --ref main
gh run list --workflow release.yml --limit 5
gh run watch <run-id> --exit-status
gh run view <run-id> --json headSha,conclusion
gh run view <run-id> --log-failed        # if it failed
```

Dispatch takes a branch or tag, not a commit SHA. Confirm the run's `headSha` is
the merge commit intended for the tag. Wait for the entire run, including scale
and both schema vendors, to pass before tagging that commit. The publish workflow
reads the latest scheduled/dispatched Release run on the exact tagged commit and
the successful `tier 1` of its merged PR. An older green run cannot hide a newer
failure or pending run. Manual publishing has the same gates.

If the tag already exists, dispatch `release.yml --ref <tag>`, wait for success,
then rerun the failed publish workflow. If `main` advanced before dispatch,
verification of the new head cannot qualify the earlier tag. No local result or
manual override replaces the exact-commit Release gate.

`make test-release` reproduces the nightly matrix sequentially, then the retained
checks, and reports nonzero test results at the end. It needs both servers,
Docker/vendor drivers, and Python 3.14.10 (or `SPEC_SQLITE354_PYTHON`) for the
SQLite 3.54 configuration. Run it only when release verification is requested.

## Commit hygiene

- Keep changes focused and atomic; update the specification before changing a contract.
- Add public API regression tests for behavior changes and record minimized oracle differences.
- Use pytest-managed database isolation and `tmp_path` for generated files; restore process state.
