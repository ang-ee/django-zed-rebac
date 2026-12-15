# Public semantic specification

The caveat value regressions generate CEL built-in parameter names and nested
JSON map/list values and compare no, partial and full contexts with SpiceDB.
Package-prefix binding refusal and the conservative known-error-beside-unknown
case pin the documented local differences. Residual cases compare 30,000 direct
readers and nested group members, bound independently caveated diamonds at 16
and 22 levels, and observe DRF's HTTP 403 through its public object gate.

Run `make spec` with the external pinned SpiceDB `serve-testing` server available.
For MySQL 8.4, set `REBAC_TEST_MYSQL_URL` and run `make spec-mysql`; use
`REBAC_SPEC_LAYOUT=registry` for the second storage layout. Both run nightly.
Install `libmysqlclient` and `pkg-config`, then the Python driver with
`uv sync --group mysql`. `spec-mysql` and `test-release` require the URL and
`MySQLdb` import before starting any suite work.
The suite has its own pytest root, settings, Django app and migrations. It imports
no legacy tests and observes the library only through documented consumer APIs.
The oracle and grammar import no library code. Ordinary worlds give both engines
the same generated Zed text; the oracle additionally receives the FK and GenericForeignKey tuples
implied by that world's rows. Built-ins use the explicit translation below.

| Environment | Default | Choices |
| --- | --- | --- |
| `REBAC_TEST_SPICEDB_ENDPOINT` | `127.0.0.1:50051` | Running serve-testing endpoint |
| `REBAC_TEST_POSTGRES_URL` | unset (SQLite) | PostgreSQL URL |
| `REBAC_TEST_MYSQL_URL` | unset | MySQL URL, with permission to create test databases |
| `REBAC_TEST_POSTGRES_BINDING` | `client` | `client`, `server` (prepare threshold 0) |
| `REBAC_SPEC_VENDOR` | PostgreSQL if its URL is set, else MySQL if its URL is set, else SQLite | `sqlite`, `postgresql`, `mysql` |
| `REBAC_SPEC_SECOND_DATABASE` | `none` | `none`, `same`, `other` |
| `REBAC_SPEC_SECOND_POSTGRES_NAME` | first PostgreSQL database name + `_two` | Separate PostgreSQL database name |
| `REBAC_SPEC_SECOND_MYSQL_NAME` | first MySQL database name + `_two` | Separate MySQL database name |
| `REBAC_SPEC_LAYOUT` | `denormalized` | `denormalized`, `registry` |
| `REBAC_SPEC_MECHANISMS` | `default` | `default`, `off`, `on`, `keys`, `keys-reach`, one switch name below |
| `REBAC_SPEC_SCOPE` | `none` | `none`, `request` |
| `REBAC_SPEC_PROFILE` | `dev` | `dev`, `pr`, `nightly` |

The seven answer-neutral switches are `REBAC_ACTOR_PROFILES`,
`REBAC_CONSTANT_ARM_REACH`, `REBAC_EVEN_EXCLUSION_FACTS`, `REBAC_CHECK_ROW_SCOPE`,
`REBAC_STRUCTURAL_PREFETCH`, `REBAC_ROW_SCOPE`, and `REBAC_BOUNDED_WALK`.
`default` leaves the library defaults intact; `off` disables all seven, `on`
enables them, and a named switch enables only that switch. `keys` sets
`REBAC_ROW_SCOPE = "keys"` and leaves every other switch at its library default.
`keys-reach` also enables `REBAC_CONSTANT_ARM_REACH`,
`REBAC_EVEN_EXCLUSION_FACTS` and `REBAC_CHECK_ROW_SCOPE` on both layouts.
`test_row_keys_origin.py` compares every dispatched statement with the
compiled control and checks the origin and outcome of each scope. The header shows the
effective values, including other read settings, the runtime SQLite version and
the declared SpiceDB pin. Display fields and trusted IDs retain their defaults:
they change delivery or malformed-identity behavior. PostgreSQL JIT is disabled
through connection options, as row scope requires for practical costs.
Only the spec app's migrations temporarily disable automatic preparation: its
Django FK AddField DDL contains several commands in one statement. Contrib and
rebac migrations keep `prepare_threshold=0` in the server-binding suite, as do
all permission statements; the threshold is restored after each spec migration.

Profiles and per-test timeouts have one definition in `conftest.py`: dev uses
8 examples / 900 seconds, pr 64 / 1,800 seconds, nightly 512 / 14,400 seconds.
The pr profile is derandomized. Dev/nightly retain examples under
`spec/.hypothesis`. `ARGS` accepts pytest options, including selections and
`--hypothesis-seed`. `SPEC_WORKERS` accepts 1–4; the default is 4. Hypothesis
prints its phase counts; liveness sample counts are also printed explicitly.
Generation, targeting and shrinking are enabled; argument explanation is disabled
because the collected cell differences already identify each wrong answer.

Every semantic example is one world observed through checks, scoped querysets
and subject lookup. All cells are collected before one assertion lists every
difference, including read exceptions. Each example also compares list and
subject-lookup answers against its own checks. Plain actors and subject-set
actors have separate properties, so a known subject-set defect does not end a
plain-actor example. Lookup comparisons preserve wildcard classes and exclusions;
a redundant concrete member of an unrestricted class is normalized away. Finite
surface-agreement checks expand classes only within the generated actor universe.
Oracle subject-relation requests come from schema declarations, not stored facts.

The grammar declares relation kinds and a ranked permission graph. Populations
contain 1–5 IDs per type. Facts are drawn early, separately for each relation,
with a minimum size and witness facts. Permissions include live union,
intersection, grant-removing exclusion, tuple/field arrows, nested subject sets,
wildcards and permission references, plus generated nested expression trees.
All generated edges are acyclic. The graph's back-edge policy has a central
recursion switch for future bounded-recursion work; it is zero in every grammar.
This semantic grammar has no caveats, expiration or constants; the separate
surface worlds below generate caveats too.

SpiceDB checks the actual witness verdicts before a construct is labelled live.
`hypothesis.event` records liveness and `target` steers expression size and live
construct count. A separate sample for each grammar, independent of library
failures, rejects any required construct below 30% liveness. Its rates and sample
counts are printed by pytest, including under pr.

The database fixture allows autocommit. Materialization uses public
`install_schema`, Django creates, `system_context` and `write_relationships` in a
transaction that commits before observations. Each example then flushes its
isolated worker database through Django's public command and resets the backend.
Rows are inserted before their foreign keys are linked, so cycles and forward
references also work with MySQL's immediate foreign-key checks.
Every example and shrink has its own SpiceDB bearer token. Request observations
use `evaluator_scope`, and checks route through `current_evaluator().check`.
All actual oracle reads request full consistency; immutable per-world check
responses can be reused for liveness and comparison.

`test_read_paths.py` prints statement counts and fingerprints for a repeatable
committed world. One fixed constant backing supplies the inherited advice that
check row scope requires; the test-side projector owns its tuples too. This is a
path diagnostic, not an extension of the generated semantic family. Structural
prefetch and bounded walk remain configured but need their own observer families.

The three original shrunk worlds are explicit `@example` values in
`scenarios/examples.py`, with no version-bound replay blobs. Separate properties
pin wildcard subtraction and transitive-wildcard schema refusal. Findings
remain ordinary failing tests; there are no expected-failure or skip markers.

`contracts.toml` is the contract catalogue: every promise the documentation makes,
with a `priority` (P1, P2, P3) and, where the library does not meet an intended
rule yet, `status = "known-defect"`. Collection requires every test to name an
existing catalogue ID; it does not yet require a test for every P1 entry.

Explicit cases cover subject-set exclusion, wildcard set algebra,
source validation, and stored membership beyond `REBAC_DEPTH_LIMIT`, including
components spanning types and multiple internal edges. Both observers preserve
wildcard exclusions. An anonymous singleton whose id is `*` is distinct from a
wildcard class.

The built-in property uses a test-owned translation: `authenticated` becomes a
synthetic wildcard relation for every declared non-anonymous type, and
`anonymous` becomes a synthetic relation to one concrete anonymous singleton
whose id maps back to `*`. This translation is exact for plain actors and the
canonical anonymous actor. Qualified actors are excluded from this property:
SpiceDB Check admits them through wildcards, but Lookups do not; the documented
`authenticated` term admits them on point checks. Noncanonical ids of the
anonymous type are also outside this translation.
The existing generated grammar still observes qualified actors directly.

Explicit examples compare conditional checks (including missing parameter names),
expiration, backed and reflexive paths, and nested stored components. A 44-group
diamond has a five-second point-check budget. A 3000-group chain pins the local
exact answer and the oracle's documented dispatch-depth refusal. Schema wildcard
reach has a three-second diamond validation budget. Public SQL capture bounds
profile-pruned statements without inspecting compiler structures.

Generated group wildcards include qualified actors. A plain wildcard grant is
NO locally (SpiceDB Lookups), even when SpiceDB Check says HAS. The required right
intersection operand and excluded expressions use Check's wildcard coverage,
including nested expressions. All local enumeration members must satisfy that
safe Check decision. Subject lookup also applies SpiceDB LookupSubjects'
absence of qualified wildcard identities inside intersections; LookupResources
can include that actor. The differences between the three RPCs are compared
explicitly, never treated as a general license for differences.

The upgrade example uses Django's historical-model API to seed data predating
the stricter schema writer. It observes refusal and repair through public
commands, with startup checks enabled. There are no private rebac imports.

LookupResources uses the left intersection operand to find candidates: a
qualified viewer is listed for `viewer & public`, but not `public & viewer`,
though Check admits both. The local granting/constraint distinction follows
that ordering. LookupSubjects excludes qualified wildcard identities in either
order, then the local safe Check bound removes any wildcard-banned identity.

The `test_security_*` families specify DRF authentication and candidate creates,
MCP transport identity and metadata opt-in, relationship identity and TOUCH/delete
against SpiceDB, canonical model IDs, audit actors and mutation entry points,
and omitted-field inspection. Their generated worlds commit before observations.
The migration case seeds duplicate identities through the documented low-level
managers at the old migration state, upgrades through Django's command, and checks
both physical relationship tables and the collapse log. Corrected expectations
reuse catalogue IDs.

The security regressions also cover unintegrated and function DRF views,
non-strict anonymous scoping, configured resolver delegation, deferred rendering,
async resolvers, native middleware lifetimes, caveated revoke counts, stored ID scanning,
transactional TOUCH audit snapshots, cleanup batching, audit routing and anonymous
MCP transport context. Migration observations check that the old uniqueness rule
still holds during collapse and that the public log retains full removed rows.
Sync publication is observed through the documented `SchemaGeneration.revision`
model field; unchanged publication emits no policy-change audit row.

The second-database dimension creates a real `second` alias, never a mirror.
`same` uses two databases of the selected vendor; `other` uses SQLite beside
PostgreSQL or MySQL, and PostgreSQL beside SQLite. PostgreSQL names here are `rebac_test_sec` and
`rebac_test_sec_two` (pytest adds its isolated test prefix and worker suffix).
For SQLite first and PostgreSQL second, set `REBAC_SPEC_VENDOR=sqlite` as well
as the PostgreSQL URL. Without a URL that configuration is an error.
`none` creates only `default` and deselects the explicitly marked
`second_database` probes; the run header records this dimension. The canonical-ID
probes use the real second store. Single-store schema checks explicitly name
`default`; the command startup/repair probe requests every configured database.

`test_read_surfaces.py` observes each generated caveated world through
point and evaluator checks, Boolean checks, ordered bulk checks, `held` and
`held_many`, resource and subject lookup, model-level checks, querysets, loaded
instances, field visibility in all four modes, `readable`, lazy permission
projections and `SubjectIdentity`, and virtual candidate checks. `check_many`
has no documented public entry point: its consumer surface is
`check_bulk_permissions`, compared with SpiceDB's bulk RPC. No private import
is used to invent another observation. The candidate's uncaveated overlay is
also persisted in the same world; arrows still encounter existing caveats.
Each world runs on the second alias too when configured, with an ungranted
default store as a control. Tuple-only identities belong to lookup but not to
the model-row queryset. Conditional grants are omitted by enumeration;
querysets and field materialization carry no request caveat context. A separate
depth case observes the documented raised-check/omitted-read distinction.

`test_databases.py` uses stores with different constant witnesses, direct
grants and caveat verdicts. One unqualified nested queryset is reused across
both connections in `In`, `Exists`, `Subquery`, raw Django `Query` and copied
queryset positions, including field gates. Explicit queryset reads, post-fetch
checks, backend routing and write/candidate/cleanup routing are observed too.
The test router moves the whole authorization store together, respecting E015.

`test_read_consistency.py` observes the same surfaces before and after library
revokes, grants and caveat TOUCH writes, with the same writes sent to SpiceDB.
Within a scope, read sets may narrow after a library write but may not widen;
point decisions and the next scope must agree exactly. The staleness bound permits cached
out-of-band answers only until explicit invalidation or the end of one request
or subscription emission. Historical Django models simulate migration-style
writes without runtime hooks or raw SQL; both grants and revokes must be seen
at those boundaries. No-scope runs must see them immediately. The observed
before/during/required-after answers are printed as `spec.od2` diagnostics.

`test_write_gates.py` holds invariant 5d: a write never widens what anyone can
do. Each test makes a public ORM write the rule refuses (a delete that lifts an
exclusion, a reverse FK move, a crafted `Case`, literal SQL behind a `When` or
an annotation, a through-model or base-manager write, a database-level
`on_delete`), checks through public reads that nothing changed, then makes the
same write once the actor holds what the rule asks, so a refusal of every such
write fails. The statements each denied and each authorized call issued are
printed as `spec.denied_statements` and `spec.allowed_statements`.


DRF identity comes from the middleware and the permission hook, with no automatic wrapping.
The HTTP regressions exercise ASGI/WSGI, inner/template middleware and error
handlers, caches with enforcement on/off, native method overrides, streaming and
FileResponse, anonymous pre-dispatch reads and missing-permission warnings.
`RebacIdentity` is used where application permissions live elsewhere; deliberately
unintegrated views remain anonymous. Relationship cost observations cover batch
snapshots and audit inserts. The disjoint-writer test synchronizes simultaneous
captures on databases with row locks; SQLite exercises those mutations serially
and reports that distinction. No skip or expected-failure hides either outcome.
The registered model subject fixture is fixed at app import, not registered by an
individual test. Migration logs include readable registry resource/subject IDs.

Probes delete 70,000 relationship rows through both object cleanup and schema
retirement with audit on and off, checking complete revokes only when enabled.
Cleanup and filter deletes also race a TOUCH paused between lock batches: both
audit modes retain binary identity lock order and delete the captured keys. Overlapping
200-tuple TOUCH batches arrive in opposite order and rendezvous at their first
lock batch on PostgreSQL, in either layout; SQLite records serial execution.
Request-entry probes cover strict/non-strict mode under WSGI and ASGI, inner
middleware and unresolved 404/500 handlers, with inherited actor and sudo scopes.
Identified DRF wrappers, class metadata, unwrapped chains, composed identity permissions,
API roots and suffix aliases exercise middleware and W018 together. Migration
probes require sensitive duplicate context only in explicitly enabled DEBUG logs.

F1 exercises stock Django admin URLs (index, app index, change list, change,
add and history), ordinary variadic functions, bound methods, callable objects
and partials as normal and superuser session identities. They produce no W018;
identified DRF targets remain anonymous until their identity permission runs.
Two further concurrent TOUCH probes use different overlapping 200-tuple batches
whose shared identities (`B`/`a` and `user_2`/`user-1`) cross batch boundaries and
sort differently under locale and binary collation. They record the database's
natural order and check committed audits; both physical layouts run the same
probe. SQLite records serial execution because it has no row locks.

W1 generic worlds contain single-type and marked multi-type relations on the
declaring model's GenericForeignKey. The test-side projector emits an edge only
when the generated content type is declared and its target row exists.
Generated generic arrows also appear directly in compound expressions, with shared
filters, missing targets and optional recursion over acyclic GFK rows.
SQL captures compare the exact per-type and multi-type compiled statements for scopes,
points, constants, bounded checks and accessible resources; subject traversal
compares statement multisets because query order may differ. No compiler imports
or SQL normalization participate. Explicit cases cover filters, unknown/empty
candidates, missing arrow targets, residual caveats and retargeting refusal.
