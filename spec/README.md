# Public semantic specification — B1

Run `make spec`. This root does not load the legacy suite's pytest configuration,
settings, fixtures, models or oracles. The target schedules tests across at most
four workers; each property has a 300-second timeout to include database setup
and shrinking. `ARGS` accepts ordinary pytest selection and Hypothesis options.

The caller supplies the pinned `serve-testing` server. Its image and digest are
recorded in `surfaces/spicedb.py`; the header states the expected pin, not a
verification of an externally managed container. Every example, replay and
shrink gets a new bearer token. Every RPC has a deadline; reads request full
consistency. An unavailable server is an error.

| Environment | Default | Choices |
| --- | --- | --- |
| `REBAC_TEST_SPICEDB_ENDPOINT` | `127.0.0.1:50051` | Running serve-testing endpoint |
| `REBAC_TEST_POSTGRES_URL` | unset (SQLite) | PostgreSQL URL |
| `REBAC_TEST_POSTGRES_BINDING` | `client` | `client`, `server` (prepare threshold 0) |
| `REBAC_SPEC_LAYOUT` | `denormalized` | `denormalized`, `registry` |
| `REBAC_SPEC_MECHANISMS` | `off` | `off`, `on` |
| `REBAC_SPEC_SCOPE` | `none` | `none`, `request` |
| `REBAC_SPEC_PROFILE` | `dev` | `dev` (8 examples/property), `pr` (64, derandomized), `nightly` (512) |

Six semantic shapes across three observers give 18 properties and up to 144
generated examples in a successful dev run. Hypothesis prints actual generation,
replay and shrink statistics. For the same generated sequence across dimensions,
pass `ARGS=--hypothesis-seed=20261204`; normally dev/nightly retain their example
database under `spec/.hypothesis`. Profiles bound examples, not correctness.

The generator owns the Zed text, finite resource/subject universe, FK row values
and tuples. Every model has at least one row, including rows with no tuples;
subjects are included whether or not any fact names them.
Permissions have acyclic stages, nested binary operators and permission
references. Subject-set membership has two levels; tuple and field arrows can
feed composed permissions. Self-FKs point only to earlier rows. Policies include
no recursion, caveats, expiration, constants or write-shaped wildcard permissions.
The oracle uses the same text, plus projected tuples for the generator's FK
values. Neither the generator nor the oracle imports `rebac` or its parser.

Local installation uses `rebac.testing.install_schema`; rows use Django's public
create API inside `system_context`, and stored tuples use `write_relationships`.
An inner atomic block rolls back every invocation, even a failed materialization;
`reset_backend` and `zookie_scope` isolate process state. The request dimension
wraps the observations in `evaluator_scope`. Transactional isolation means the
documented decision cache may decline retention; this pass does not claim to
test cache costs or post-commit reuse.

Mechanisms toggles actor profiles, constant-arm reach, even-exclusion facts,
check row scope, structural prefetch, row scope and bounded walk. Constant-arm,
prefetch and bounded-walk paths need later families to exercise their specialized
surfaces. Display-fields and trusted-IDs are excluded because their documented
contracts change delivery or invalid-identity behavior. PostgreSQL JIT is
disabled through connection options, as required by row scope.

Every test names its contracts in `contracts.toml`; collection rejects missing
or unknown IDs and, for whole-root collection, entries with no test. Tests compare
all generated permissions, resources and actors, rather than selected grant
witnesses. `LookupSubjects` has no actor input and is queried per resource,
permission and subject type. Assertions include the exact differing cell and
Hypothesis prints the shrunk schema, rows, tuple projection and universe.

**Open contract boundary:** the public subject-lookup documentation specifies
`Iterable[SubjectRef]` but does not define wildcard or wildcard-minus-exclusions
representation. SpiceDB returns both a wildcard and its exclusions. The lookup
test reports this gap as a failure when encountered, preserving the raw answers;
it does not silently expand a wildcard, omit exclusions or label an unspecified
representation a library bug. Concrete lookup comparisons and all wildcard
check/queryset comparisons remain executable. Subject-set actors are checked
explicitly. The library lookup filters only by type, whereas SpiceDB additionally
filters by subject relation: the oracle unions concrete lookup with an explicit
lookup for each relation-qualified subject shape in the generated universe.

SpiceDB refuses wildcard membership transitively included via a subject set,
despite the library's Zed guide describing its local propagation. Mixed policies
therefore keep membership relations concrete and put wildcards directly on the
resource's reader relation; schema refusals are never caught or discarded.

This pass changes neither production code nor the old test suite. Differences
are left failing for review. No test is skipped or xfailed to hide one.

`counterexamples/` preserves the complete shrunk schemas and JSON worlds from
verification, with actual/expected observations and Hypothesis replay blobs.
These are evidence artifacts; the failing generated properties remain in place.
See [the B1 report](REPORT.md) for exact commands, results and limitations.
