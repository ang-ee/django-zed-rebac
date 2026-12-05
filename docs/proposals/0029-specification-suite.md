# Proposal 0029: the public specification becomes the CI gate

**Status:** accepted for the 0.42.0 cutover (2026-12-04). The matrix sizing and
measurements below record the initial cutover; current shard counts, timing
refresh and release dispatch instructions are in
[ARCHITECTURE.md § Test tiers](../ARCHITECTURE.md#test-tiers) and CONTRIBUTING.md.
**Supersedes:** [0010 — test suite tiers](0010-test-suite-tiers.md).

## Decision

Replace the behavioural suite with the executable specification in `spec/`.
Tests use documented public APIs and contract catalogue IDs. The generator
supplies its own Zed and facts to the library and to SpiceDB v1.57.1, pinned by
digest in the oracle module. Neither the generator nor the oracle derives its
expected answers from the library. Mismatches remain failures and shrink to
counterexamples; only the architecture's explicit divergences are permitted.

Vendor, binding, layout, read mechanisms, evaluator scope and second database
are run-level dimensions. The dev/pr/nightly Hypothesis profiles control the
example budget without changing semantics. A test must name existing contracts.
For 0.42.0, catalogue coverage reports counts by priority and unnamed P1 IDs
without failing. The remaining P1 coverage follows in 0.42.x. This release
exception does not excuse failures of tests already present.

## Gates

PRs run quality and four configurations: SQLite/default/request/same;
PostgreSQL 16 server binding/on/request/other; PostgreSQL 16 client
binding/registry/default/none/same; and Python 3.14.10's SQLite 3.54 on the
explicit semantic-module list. The first three run the entire specification.
The oracle's digest is also the provisioning pin. All jobs start it in a step.

Each configuration has four duration-balanced pytest-split shards, three
workers, random pytest order with a printed seed, and a 12-minute job limit.
Full pr runs previously measured 7–17 minutes locally on three workers.
Committed timing weights keep partitioning reproducible; output timings never
change a running matrix's input. GitHub wall times are release evidence and
are checked before a release. The required check remains `tier 1`, now
an aggregate requiring quality and every shard to pass.

Cutover qualification remains incomplete: the full local dev check passed in
175.10 seconds, but several PR shards reached the 660-second command budget.
The available local PostgreSQL was 18.6; CI pins 16. A timeout is a failed gate,
not evidence that the passing-runtime target has been met.

Nightly runs the nightly profile in the same configurations plus each of the
seven read mechanisms alone and all off (on PostgreSQL server binding), and
all retained checks. One "Nightly failure" issue links the run and failing jobs;
a green run closes it. Publishing a tag, including by manual dispatch, requires
the merged PR aggregate and the latest nightly/dispatched Release run on that
exact commit to succeed. A prior successful run cannot hide a newer failure.

## Retirement and local work

Delete the old suite except scale plans and limitations, policy/scope benchmarks,
schema-vendor contracts, typing checks, and their needed support. Extract vendor
helpers rather than retaining unrelated test modules. Keep the old test app's
migration chain for vendor upgrades. The specification imports nothing from it.
There is no in-process reference or frozen walker suite after the cutover.

`make check` runs quality plus SQLite/dev; `make test-pg` runs the whole
specification on PostgreSQL/dev. `make spec-ci` reproduces one CI shard.
`make test-release` runs the nightly matrix locally, including retained checks,
and continues after a failing part. Scale runs alone. `make spicedb-up` prints
the endpoint export, like `make pg-up` does for PostgreSQL.

The suite stays at `spec/` while the retained legacy parts live in `tests/`;
Make and the workflow matrix keep the root path explicit, so a later rename is one change. No library behavior,
release version or contract catalogue changes are part of this decision.

The normative commands and budgets are in
[ARCHITECTURE § Testing](../ARCHITECTURE.md#testing).
