# ROADMAP

## 1.0: integrate at Django's ORM, not at the consumer's models

The engine has the shape it will keep: the SpiceDB schema, permissions
compiled to queries over the application's own tables
([proposal 0015](./proposals/0015-permissions-compiled-to-queries.md)),
strict-by-default scoping, audited bypass, and three test tiers. What is not
fixed is the layer that connects the engine to Django. That layer attaches to
each model
(`RebacMixin`, `RebacTrackedMixin`) and then chases every other way Django
touches a row: patched related managers, a replaced through-model manager,
signals on third-party models, collector hooks, twelve `ContextVar`s. Four
fix rounds in 0.24.0 each closed some write paths and opened others, because
the gate re-implements Django's query semantics in Python and the engine
never sees the statement Django is about to run. Since 0.42.0 the owners
close the write paths proposals 0011 and 0013 listed, deciding a watched
expression on the value the database computes (`spec/test_write_gates.py`);
the stale-override behavior catalogued as `WRITE.override-stale` remains
(proposal 0012).

1.0 moves the integration to the one place every ORM statement passes
through, Django's SQL compilers, and removes everything that existed to
work around not being there. It is one breaking migration for consumers,
so the storage and identity changes ride with it.

### Order of work

1. **Proposal 0013 spike: read scope at the compiler.** A `rebac.db.backends.postgresql`
   wrapper whose select compiler adds the scope predicate for the base-table
   alias only. Use `spec/test_read_surfaces.py` for public-answer scenarios;
   the spike must also compare base-table scope SQL byte for byte with
   `RebacQuerySet`, on SQLite and PostgreSQL. If it differs, the design is
   wrong at the cheapest point to find out. Days, not weeks.
2. **Read scope for every alias.** Joined tables, `Subquery`, `Exists`,
   combined queries, prefetches; field read gates as `NULL` projection of
   gated columns. The scope of an alias is the compiled predicate at that
   alias's identity column (proposal 0015 § 9). `select_related` and bare
   `prefetch_related` become safe; W003 is retired.
3. **Writes at the insert, update and delete compilers.** One gate computed
   from the statement's `Query`: frozen rows as a subquery, written values
   evaluated by the database, the backed-edge rule of invariant 5d applied
   once (proposal 0011's rule).
   Delete the related-manager patches, the through-manager swap, the
   `_base_manager` injection, the tracked signals, `RebacTrackedMixin`,
   `REBAC_TRACKED_MODELS` and the write overrides on `RebacMixin` and
   `RebacQuerySet`. `spec/test_write_gates.py` is its acceptance suite.
   Nothing is maintained after a write, so this step exists for the gates
   alone: invariant 5d stays (proposal 0015 § 13 is decided).
4. **The actor carrier.** Open. The review of proposal 0013 after 0.25.0
   ([0013-review-engine-shape](./proposals/0013-review-engine-shape.md))
   found that `Query._hints` does not exist and that Django builds a fresh
   `Query` for every related manager, `save()`, cascade and default prefetch,
   so a carrier on the `Query` alone cannot be the design. The requirement
   stands: `with_actor()` stores the actor where the compiler can read it,
   so a pinned actor still outranks the ambient one and reaches subqueries
   and prefetches; `actor_context()` and the middleware stay the ambient
   source; `RebacMixin` keeps `check_access`, `with_actor` and `sudo`
   as conveniences and becomes optional. Opt-in moves to the schema: a model
   is a resource because the `.zed` schema declares its type.
5. **Single storage.** Drop registry mode (`RelationshipRegistry`,
   `RebacResource`, the lookup-rewriting queryset, `migrate-storage`, W005,
   `REBAC_LOCAL_BACKEND_STORAGE`) and the storage axis in tests. One source
   table in wire form; the migration refuses to run while registry rows
   exist.
6. **Identity as a stored column: dropped.** A compiled statement never
   converts a model column; a tuple column is converted where the two meet
   (proposal 0015 § 2), so no resource model needs a stored wire id.
7. **One bypass primitive** with an explicit audit flag and reason, replacing
   the `sudo`/`system_context` block, queryset and instance variants and the
   engine's reason-string captures. **Overrides as AST operations** on named
   nodes, validated at save time, with stale narrowing overrides failing
   closed per name (proposal 0012's override half).
8. Extend the public specification and its contract coverage in parallel with
   the above. The pinned SpiceDB conformance suite now runs from `spec/`;
   it does not inspect the compilers.

### What 1.0 does not change

The schema language and SpiceDB wire compatibility, the permission compiler
(`rebac.compile`) and what the library stores, the audit event table,
the DRF, MCP and GraphQL adapters, the system-check framework, and the test
tiers. `raw()`, `extra()` and `cursor.execute` stay outside the compilers
and stay refused under scope.

### Consumer migration, once

Set `DATABASES[...]["ENGINE"]` to the REBAC wrapper (a check, `rebac.E022`,
fails startup if a resource model's database is not wrapped); run the storage
migration; remove `RebacTrackedMixin` and `REBAC_TRACKED_MODELS`;
drop `with_actor` from `select_related`/`prefetch_related` workarounds.

### Measurements that decide it

- Spike parity: byte-identical scope SQL on the parity suites.
- Write cost: one gate query per affected declaring type per statement; a
  100,000-row update on SQLite and PostgreSQL completes within a budget still
  to be set; the retained scale suite measures read plans separately.
- Query plans of compiled scopes on a PostgreSQL database of tens of millions
  of rows (proposal 0015, gate G1): under trial, not verified.
- Public security and write-gate regressions in `spec/test_security_*.py` and
  `spec/test_write_gates.py` satisfy their declared contracts.
- `make test-release` green on SQLite, PostgreSQL 16 and MySQL 8.4.

## Product roadmap

- [x] 0.24.0 test tiers, 49 engine fixes, pinned design gaps (proposals 0010
  to 0013).
  - Shipped surface: `make check` / `make test-pg` / `make test-release`;
    94 security tests; the fixes listed in CHANGELOG 0.24.0; strict expected
    failures for every known fail-open path, each naming its proposal.
  - Follow-ups: 1.0 above.

- [x] Permissions compiled to queries (proposal 0015; released 0.25.0, 2026-10-02).
  - Shipped surface: `rebac.compile`; no table that holds a row per
    application row and no build step; recursion unrolled to
    `REBAC_DEPTH_LIMIT`; gated queryset writes that select, gate and write
    their rows by key; policy writes serialized on the generation row;
    migrations `0008` and `0009`. It replaces the derived permission store of
    0.23.0 with its commands, checks and settings (CHANGELOG 0.25.0).
  - Follow-ups: the trial on a consumer database at scale (gate G1); the
    decision on the write gates (proposal 0015 § 13); a scale suite; a
    recursion mechanism without a bound, if a deployment needs one.

- [x] 0.23.0: complete subject expansion, W010, reference/differential suites
  and PostgreSQL CI.

- [x] Public specification and pinned SpiceDB conformance suite (0.42.0).
  - `make spec` compares generated schemas and facts with SpiceDB through
    public check, lookup and queryset surfaces. Test-owned projections turn
    field and constant backings into oracle tuples. The library's walker and
    reference suites are retired; scale, benchmark, vendors and typing remain.
  - PR and nightly gates use run-level dimensions and Hypothesis profiles;
    see [ARCHITECTURE.md § Testing](./ARCHITECTURE.md#testing) and proposal 0029.
    Deliberate divergences are listed in the architecture.
  - Follow-ups: unnamed P1 catalogue entries report without failing for
    0.42.0; complete that coverage in 0.42.x. Qualify shard budgets from green
    PR CI timings before release. The test-side projector informs the remote
    adapter below without becoming part of the runtime.

- [ ] Implement `SpiceDBBackend`.
  - Why: the public backend boundary is in place, but
    `src/rebac/backends/spicedb.py` is still an explicit stub.
  - Outcome: `REBAC_BACKEND = "spicedb"` becomes a supported runtime path,
    with `authzed-py` wiring, schema push, Zookie translation, and
    cross-backend contract tests.
  - Include: a library-owned projector/reconciler for every live backing —
    forward FK, reverse/many-to-many and filtered paths declared with
    `// rebac:field=...`, attribute containers declared with
    `// rebac:attribute=...`, and const relations — so SpiceDB receives
    ordinary relationship tuples while consumers keep writing normal Django
    fields. ARCHITECTURE.md § Field-backed structural relations lists the
    projection burden per kind.

- [x] Implement MCP tool integration (0.11.0).
  - Outcome: proposal 0004 ships as `rebac.mcp.rebac_mcp_tool` with
    fail-closed actor resolution and sync/async tool support.

- [x] Decide the LocalBackend registry-storage default: resolved by 1.0 step 5,
  single storage. Registry mode is deprecated in 0.42.4 and removed in 1.0; denormalized is the recommended layout.
