# Changelog

All notable changes to `django-zed-rebac` are tracked here. The project is in
pre-1.0; breaking changes within a minor version are explicitly called out.

## [Unreleased]

## [0.51.0] - 2026-12-24

### Changed

A behaviour change for consumers that opted into `REBAC_DISPLAY_FIELDS`.

- **A caller-supplied to-one `Prefetch` level delivers display rows.** Under
  `REBAC_DISPLAY_FIELDS`, a `Prefetch` level of a forward foreign key or
  one-to-one, or of a reverse one-to-one, whose model declares display fields is
  delivered as a joined row is: `fallback` adds, as display rows for the
  queryset's actor, the rows its own filters select that the actor may not read;
  `True` delivers every row its filters select as a display row. A related object
  that read as missing on such a level is now its display row, and
  `rebac_prefetch_related()` yields display rows the same way. To-many levels are
  not delivered.
  - A display row carries only its key and declared display fields: none of the
    caller's annotations, joined rows or projection, and no read bypass on to its
    relations. A target the caller's filters exclude stays absent.
  - **Refused:** such a level may filter, group or deduplicate only on the
    model's key, the relation's matching key and its declared display fields, and
    only through subqueries, at any depth, scoped to the actor or carrying their
    own `sudo()` or `system_context()` as the statement compiles them (a plain or
    base-manager queryset, also one given to `Prefetch()`, and one built under the
    actor but read in a `system_context()` block are not). Nor may it combine a
    sliced queryset with `|` or `^`; an unsliced combination is checked as its own
    conditions. Anything else raises `PermissionDenied`, as a filter on a gated
    field does, and field read gates refuse its filters in both modes. The target's
    default-manager filters count as the level's: declare such a column (an
    archive flag, say) a display field, drop the filter, or run under `sudo()`.
    Ordering, and a subquery the level only selects or orders by, are not refused:
    they decide none of its rows.
  - Reverse one-to-one and `to_field` levels are matched. On a forward one-to-one
    level each display row keeps Django's reverse cache, and a one-to-one level
    Django already read is not read again; a level with no missing target makes
    no extra query.
  - Unchanged: `GenericPrefetch` levels, levels without an actor or in a bypass,
    models that declare no display fields, and the setting off
    (`ENF.display-fields-prefetch`).

## [0.50.9] - 2026-12-23

### Changed

- **A read covered by the actor's constant grants carries no scope.** Inside an
  evaluator scope, when an actor's constant arms (an admin role, say) grant a model
  read directly, or grant every target its field arrows name, a read of the model's
  read action compiles to the policy fence alone, in set and per-row form. Behaviour
  change for that actor only: rows whose fields resolve to none of the named targets
  (a null or dangling foreign key, an empty, missing or other-type generic parent)
  become visible, and a revocation applies from the next evaluator scope (request).
  `held()`/`held_many()` follow the reads; other actors and actions, write and delete
  guards, single checks and reads outside an evaluator scope keep the exact policy.
  Scope counters report `covered`. A read that is not covered (an admin's read that
  also needs a non-admin grant, say) still compiles each field arm to a covered
  target in positive position as its link's existence test instead of the target's
  readable set; other arms stay exact.

### Fixed

- **A slotted PostgreSQL read no longer rebuilds its readable union per row.** A
  read bound to 5–256 literal identities keeps its union of readable model ids
  to those identities, a filter PostgreSQL pushes into each arm. Unbounded, the
  union enumerated every readable row and a nested loop could rebuild it once
  per identity. For a reader whose scope compiles over ~500,000 readable
  messages, a 25-message page read fell from about 8–10 s to under 50 ms.
  Results are unchanged.
- **A restricted nested scope no longer rescans its readable set per row on
  PostgreSQL 18.** An uncorrelated subquery with an equality or `IN` filter on
  the scoped table (`status IN (...)`, a foreign-key list) wrapped its
  membership in `COALESCE(id IN readable_ids, FALSE)`. When the readable set
  did not fit hash memory, PostgreSQL rescanned it once per candidate row.
  Such membership now keeps its semi-join, as on earlier versions. The case
  the wrap was added for in 0.50.3 has needed no wrap since 0.50.7, when
  generic content types became scalar subqueries; it measures the same with
  or without it. For a reader whose scope compiles over ~500,000 readable
  messages, two grouped inbox pages fell from about 185 s and 23 s to 4.4 s and
  2.1 s. Correlated subqueries keep the wrap. Results are unchanged.
- **The sparse-member broad-listing scale cells are no longer known timeouts.**
  They complete in well under a second on PostgreSQL 16 and 17, so their frozen
  timeout entries, and the harness branch that only explained them, are removed.

## [0.50.8] - 2026-12-22

### Fixed

- A compiled PostgreSQL read builds each uncorrelated readable set once per
  statement as a `MATERIALIZED` id set. Inline, the planner could rescan the whole
  readable union for every outer row, so a read filtered to readable related
  rows (messages of readable threads) took minutes. Results are unchanged.

## [0.50.7] - 2026-12-22

0.50.5 and 0.50.6 were never published to PyPI: their version-bump commits
reached `main` only inside a merge, which the tag-driven publish gate cannot
qualify. Their changes, listed in their own sections below, ship in 0.50.7
together with the changes listed here.

### Added

- `REBAC_KEPT_STATEMENT_BYTES` bounds compiled statements per process
  (default 32 MiB). The `count_scopes()` context reports current bytes and
  entries and counts oversized templates that serve a read without being kept.
- `rebac scope-sizes` and `rebac.testing.scope_sizes()` compare permission
  statement sizes and timings with the compiled control on a database copy.
  `count_scopes()` now reports structural and physical counts at dispatch.
- Experimental `REBAC_ROW_SCOPE = "keys"` classifies scopes by purpose and
  lowers supported unions and intersections to live key lookups, including
  stored arrows, two levels of subject sets, enforced forward keys, actor
  columns and fixed targets. Source filters and live witnesses still apply.
  Reverse, multi-hop and many-to-many paths bind the filters and target
  of each arm to the same related row in a separate subquery.
  Generic pointers with integer primary keys check the content type and
  the target's own rows at each hop, including for all-row permissions.
  These scopes report `lowered:unanchored`.
  In an evaluator scope, root and candidate reads can omit generic parent
  types absent from the pointer column. Embedded reads retain declared
  types. An owned write invalidates the observation. A type first stored
  by another process can be missed until invalidation or scope exit.
  A filtered constant can also exclude rows by a local flag when the
  resource identity is unique and non-null and the target uses only built-ins.
  Keys scopes honour inherited selections and fixed-target reach answers,
  rechecking selected grants in the statement that reads the rows.
  Past the grant profile bound, root and candidate reads probe uncertain
  stored kinds once per evaluator profile. A first grant committed elsewhere
  after a negative probe can be missed until refresh or scope exit.
  Readers with the same relevant profile and choices share a lowered template.
  Positive unions reuse conditions reached through aliases. Shared lookups
  have one definition. A root proved empty, including by the fallback,
  lets Django return the terminal's empty value without a data query.
  Unsupported reads keep the compiled statement and report the reason.
  Refused scopes skip speculative reach and exact-kind queries.
  On both relationship layouts, `"keys"` now allows 512 structural
  sub-selects and 16 levels on PostgreSQL and SQLite. Unmeasured vendors,
  including MySQL, keep 24 sub-selects and 8 levels. On SQLite a scope
  exceeding the connection's expression depth or compound SELECT limit
  keeps the compiled statement and reports `size`. The size record includes
  both counts on all vendors. Bind and cursor limits are unchanged.
  The default and existing correlated modes are unchanged.
- `rebac.testing.count_scopes()` distinguishes dispatched scopes, unused
  renders and paths that bypass scope rendering. It reports statement builds,
  hits and evictions, with totals in `PermissionEvaluator.stats()` while
  counting. In keys mode `rebac.rowscope.explain()` labels its prediction
  for the requested origin. Its policy plan identifies each remaining
  obstacle and each field arrow that could use a compiler-built target set.
  Compiled dispatches report all remaining policy codes. Eligible field
  arrows can use compiler-built target sets for exclusions, recursion,
  lineage and attribute backings. The size check includes named and
  expanded definitions before emitting a lowered statement.
- `rebac.testing.sweep` and `manage.py rebac sweep` compare scoped ids,
  distinct ids, counts and four point APIs under two configurations. They
  validate both configurations and compare complete three-state checks.
  The sweep reports statement builds and hits, opens a fresh evaluator for
  warm reads and fails if interleaved steps never reuse a kept statement.
  It also fails on uncovered models or a change in policy revision or
  relationship generation. Use only on a fixed test or benchmark fixture.
  The sweep resets kept statements and hashes exception messages.
- Import `schema_operation` from `rebac` to share a validated schema across
  nested calls, `statement_keys`, `by_key` and `KEY_CHUNK` to batch queryset
  writes, and `row_alias` to choose the database for a question about a row.
- `rebac.schema` now exports `find_relation`, `find_permission`,
  `field_gated_actions` and `subject_allowed_by_relation`. The public API
  includes the read-only declaration surface of `Schema`, `Definition`,
  `Relation` and `Permission`, along with `permission_sources`,
  `relation_dependencies`, `permissions_reaching_relation` and
  `permission_object_sources`. Permission expressions remain opaque.
- `queryset.scoped_for_write(reason=...)` gives a read-only, unredacted
  view of the rows a write selects for its gates. Missing authority raises
  in both strict modes. A bypass audit row records the writer only when
  `REBAC_AUDIT_ENABLED` and `REBAC_AUDIT_BYPASSES` are both on.
- `rebac.audit.AuditConfirmation` identifies the bypass audit's commit
  callback for consumers observing Django transaction hooks.
- Querysets and mixin instances expose their own pinned `sudo_reason()`.
  Import `current_sudo_reason` from `rebac` for the ambient block's reason.
- `rebac.relationship_rows()` yields ordered, lockable querysets for exact
  tuple keys on either layout. `as_tuple()` includes stored context and
  expiration. `rebac.models` publishes `RelationshipRow`, `RelationshipRows`,
  `relationship_layout()` and `active_relationship_model()`.

### Upgrade

- Migration 0015 applies NO PAD binary comparisons to `caveat_name` in
  both MySQL relationship tables. Plan for table copies and blocked writes.
  Run `manage.py migrate rebac` and verify with
  `manage.py check --database <alias>`. `rebac.E025` now checks these columns after migration. Other
  database vendors require no schema change.

### Fixed

- `by_key(rows, keys)` now reserves the parameters of the queryset, including
  its lazy permission scope, when sizing batches on the queryset's database.
  Updates also reserve their assignment parameters. Empty keys still yield
  one empty batch and an empty queryset.
- Stored schemas and their kept statements now survive switches between
  read mechanisms and changes to unrelated Django settings. Only settings
  used by schema loading or backing identity resolution invalidate loaded
  schemas on entering or leaving an override ([#138](https://github.com/ang-ee/django-zed-rebac/issues/138)).
- A relation backed by a `GenericForeignKey` compares its content-type column
  with the single id its natural key selects, instead of an `IN` subquery over
  content types. PostgreSQL evaluates the id once and can probe the type
  column's index; the `IN` semi-join was measured reading every edge row
  before matching the type, seconds per generic arm on tables with hundreds
  of thousands of edges. Answers are unchanged. On SQLite the comparison is
  one expression level deeper, so the largest scope that fits can shrink by
  one level.

## [0.50.6] - 2026-12-13

### Added

- `instance.check_candidate(action, *, context=None, consistency=None)` checks
  an action against the row's proposed relations on its write database. For
  `write` it also checks the proposed values on inherited resource tables.
  On an unsaved instance, `check_access("create")` gives the same result and
  `check_access` for other actions still asks about any row of the type.

## [0.50.5] - 2026-12-13

### Security

- Fixed #134. An evaluated queryset now reads again when the actor or bypass
  state changes. Previously it could expose another reader's rows, counts or
  membership. In strict mode without an actor or bypass,
  every operation that uses held rows now raises `MissingActorError`, including
  indexing, slicing, `first()`, `repr()`, `contains()`, `count()` and `exists()`,
  as iteration already did.

## [0.50.4] - 2026-12-11

### Performance

- New setting `REBAC_EVALUATOR_SCOPE_REUSE`, off by default. When on, the
  evaluator keeps its bounded per-id permission decisions for the lifetime of
  one active evaluator scope (a request, a check run), including for
  live-backed (`rebac:field=`) permissions and inside transactions, where
  decisions are otherwise taken per statement. Context-free `held` and
  `held_many`, guarded `select_related` admissions and field visibility share
  those decisions and ask only for ids not yet decided. A check run of 60
  decisions over three live-backed records drops from 61 statements to 4.
  Kept negative constant-arm witnesses also shrink scoped SQL; queryset
  results are never cached, and every scoped read still executes.

### Compatibility

- With the setting off, behaviour is unchanged.
- With it on, reuse ends on library relationship writes and on successful
  backing writes through rebac's write owner (including auto-created
  many-to-many through tables and owned queryset or bulk writes), and on ORM
  saves and deletes of models that back a relation. A decision taken inside a
  savepoint or transaction is never reused after it rolls back, and a copied
  context or task that outlives the scope cannot reuse its decisions.
  Expiring relations stay excluded, and schemas that declare caveats keep the
  default caching without the extension. Unowned signal-free writes
  (`QuerySet.update()`, `bulk_update()` or `bulk_create()` on a plain
  manager), commits by other processes, and database-level cascades whose
  deleted parent is not watched may stay stale until the scope ends. Keep
  scopes to one unit of work and use Django's transaction APIs. Enabling the
  setting adds no statements to unrelated saves or relationship writes.

## [0.50.3] - 2026-12-10

### Security

- Native relation loads now apply field-read gates. In 0.50.2 and earlier,
  lazy to-one access (`doc.folder`), Django's native to-one prefetch
  (`prefetch_related("folder")` without a queryset), lazy and natively
  prefetched reverse one-to-one access, and GenericForeignKey loads returned
  the reached instance with its gated fields unredacted, and a reverse
  one-to-one association could disclose a denied forward key, including after
  `refresh_from_db()` cleared a hidden cache. These paths now go through
  Django's related-object fetch protocol (`fetch_one()` and
  `get_prefetch_querysets()`) and apply the same `redact`, `omit` and `raise`
  outcomes as `select_related()`. A hidden reverse one-to-one association
  behaves as if no row existed. A traversal-only reader carries the decision
  to later hops; it confers no write authority.
- Actorless instances (base manager, hand-built, copied or unpickled) resolve
  the ambient reader for native relation loads, as related managers already
  did. Rows loaded by a sudo/system queryset keep a native-read bypass marker
  until serialization; `instance.sudo()` does not propagate to related loads.
- Unconstrained to-one joins (`ForeignObject`, `ForeignKey(db_constraint=False)`)
  could disclose whether a gated key matched a row by dropping roots with
  dangling keys. Remaining unconstrained INNER joins are now checked as
  clause reads. Hidden local `ForeignObject` columns, or either
  GenericForeignKey backing key, hide the cached association and its prefetch
  aliases.
- New system check `rebac.E033` reports a forward, reverse one-to-one or
  generic relation descriptor that another application replaced after rebac
  installed its protection.

### Performance

- PostgreSQL scopes probe a small candidate set by index instead of
  materializing the whole readable set: an equality or `IN` of at most four
  values on a unique non-null column, a genuinely correlated outer column, or
  a foreign-key `IN` over at most eight mapped parents (the shape of a small
  `prefetch_related`). Broad filters and longer lists keep their previous SQL.
  Top-level scopes keep their semi-join, so a readable set larger than hash
  memory degrades as before. On PostgreSQL 18, nested scopes keep their shared
  id sets hashable, avoiding a plan that rescanned a materialized id set once
  per outer row. Permission answers, policy fences and SQLite SQL are
  unchanged.
- Guarded `select_related` admissions share the evaluator's bounded per-id
  held decisions with field visibility. Inside an evaluator scope, sibling and
  nested prefetch lists, held-row completion and later evaluations ask only
  for ids not yet decided. The existing freshness rules still decide when a
  decision may be kept: transactions not covered by `read_snapshot()`,
  live-backed (`rebac:field=`) types, expiring relations and caveats decide
  per statement, and library relationship writes end reuse.

### Compatibility

- Native reached instances, including plain `select_related()` results, stay
  unpinned for `save()`, `delete()`, `check_access()` and related managers, as
  in 0.50.2. Unassigned redacted placeholders on them are never written by any
  save path; an explicit assignment, including `None`, is saved subject to the
  usual write gates instead of being dropped. Root rows and guarded
  `rebac_select_related()` paths keep their actor pins and existing
  redacted-save rules.
- Joins that `select_related()` creates over an unconstrained to-one key are
  promoted to LEFT joins for every `RebacQuerySet`, whatever the field-deny
  mode or bypass, so a root with a dangling key is returned instead of being
  dropped. Joins shared with a filter or annotation keep their type and
  results.
- Under enforcement, a lazy access outside an evaluator or schema scope adds
  one policy-revision read, and one admission batch when the reached model has
  read gates. Inside a scope the revision read is shared. `allow` mode,
  instances with no reader and bypassed loads add no statement. Use
  `select_related()`, `prefetch_related()` or Django's `FETCH_PEERS` in loops.

### Known limitations

- Native to-one loads keep Django's unscoped base-manager row visibility:
  they redact fields but do not apply the reached row's `read` permission.
  Use the guarded REBAC loaders or an actor-scoped `Prefetch` queryset when
  related-row admission is required.
- Unbound proxy targets and multi-table-inheritance parent-link instances
  built from a child's redacted values keep their earlier behaviour. A hidden
  and an absent reverse one-to-one row can take different numbers of
  statements.
- On PostgreSQL 18 the nested-scope change trades a measured 10× gain at 16k
  rows for about 6% at 96k rows on a large count; a single-row lookup through
  a recursive parent chain is about 3 ms slower.

## [0.50.2] - 2026-12-10

### Security

- Since field-read gates were introduced, a gate on a relation field was not
  applied to joins through that field, so lookups across it could return
  results that depend on the gated key. In `redact`, `omit` and `raise`,
  traversal now counts as reading the compared fields: both join keys and
  extra restrictions are inspected in clauses, ordering and scalar projections,
  including reverse and through-model joins, GenericRelation, django-cte
  conditions and correlated exclude parts. Live nullable INNER and multi-valued joins
  are checked even when their annotation is masked or their alias is unused,
  so counts, aggregates and paginator counts obey the same rule as iteration.
- `select_related()` redacts loaded instances' fields for nullable and non-null
  to-one keys alike, including intermediate instances and FilteredRelation
  aliases. A database-constrained non-null ForeignKey join preserves rows; an
  unused alias or masked annotation through it is not a clause read. Filtered
  conditions are inspected before compilation creates their joins. Denied forward keys hide their
  cached objects. A reverse one-to-one filtered alias is `None` both when its
  forward key is hidden and when no row matched, so attribute presence does
  not disclose the link. FK and GenericForeignKey prefetch `to_attr` aliases are
  hidden when their backing keys are redacted. `explain()`, including
  `analyze=True`, checks projections so actual distinct counts cannot disclose
  a refused projection. Native sudo/system querysets retain their own bypass
  decision for joined-instance redaction; the explicitly guarded
  `rebac_select_related()` retains its separate relation scope, limited to
  guarded paths and their descendants when mixed with native selections.

### Compatibility

- A per-row FK gate such as `read__party_b = write` now refuses filtering,
  ordering, grouping and scalar projection across that key, just as direct
  key reads were already refused, even if the returned rows would all show
  it. `readable()` does not accept relation fields. Consumers should remove
  these traversals from actor-facing filters, grouping and projections; load
  scoped instances and use their redacted values for display, or change the
  policy to grant the field independently of the row where that is intended.
  Trusted work requiring the raw traversal must explicitly use
  `sudo(reason=...)` / `system_context(reason=...)`; there is no equivalent
  relation-aware `readable()` expression. The default `allow` mode still opts
  out of field-read enforcement.
- New system-check error `rebac.E032` reports `read__<field>` when the name
  resolves to an existing field without a column on a resource-bound model:
  forward or reverse many-to-many fields, reverse FK or one-to-one relations,
  GenericRelation and GenericForeignKey cannot enforce these gates. Gate their
  concrete backing keys instead. Names that resolve to no field, such as
  `read__direct`, remain ordinary permissions and produce no diagnostic.

### Known limitations

- Unconstrained non-null to-one joins (`ForeignObject` or
  `ForeignKey(db_constraint=False)`) can drop rows with dangling keys without
  being treated as clause reads. A `ForeignObject`'s cached related object can
  also expose a redacted local key. These limitations are unchanged from 0.50.1.
- Lazy to-one reads and native to-one prefetch use Django's unscoped base
  manager. A readable root with an ungated FK can still obtain an intermediate
  instance whose own fields are unredacted through those paths. Lazy reverse
  one-to-one access and native reverse one-to-one prefetch can reveal the
  gated forward key through the association. `refresh_from_db()` clears a
  hidden reverse cache and reopens that lazy path. Use the REBAC relation
  loaders or explicit actor-scoped `Prefetch` querysets. This release does not
  install lazy read descriptors or change the unscoped base-manager contract.

## [0.50.1] - 2026-12-10

### Security

- Field-read guards now inspect a django-cte join's own condition. In 0.50.0
  and earlier, under the `redact`, `omit` and `raise` field-read modes, a
  protected queryset joined with `cte.join(rows, ..., field=value)` on a gated
  column answered `count()` and `exists()` from that condition, so the answers
  depended on the gated value; iteration, `values()`, `first()`, `aggregate()`
  and SQL rendering raised `AttributeError` instead. The condition is now
  refused as `filter(field=value)` is, for local and related gated columns,
  inner and outer joins, and every consumer; hand-written SQL in a join
  condition is refused as hand-written SQL. The default `allow` mode does not
  enforce field gates and is unaffected.

### Fixed

- Lazy queryset compilation shares the enclosing schema operation's validated
  policy through scope preparation and field-read guards, including subqueries,
  annotations, CTE bodies and set operands. A bare compile with a warm schema
  validates the revision once; the pin ends after rendering, including on
  failure. SQL compilation still scopes or refuses, and every permission
  statement retains its policy fence.
- Field-guard ordering inspection no longer prepares another permission scope
  or reads the actor's grant profile; its inspection compiler refuses SQL
  rendering and execution, preserving scope-or-refuse for statement compilers.
- Compiler extensions installed after creation retain their `as_sql` methods.
  The schema bracket now lives on the compiler class, eliminating the bound
  method reference cycle and clearing pending pins after successful or failed
  renders.
- Joining a django-cte CTE onto a protected queryset no longer raises
  `AttributeError` in field-read modes other than `allow`. CTE bodies retain
  their own scope and field guards, and the join condition is guarded (see
  Security). This crash existed since 0.25.2.

### Clarified

- A bare compiler validates policy at creation. If another process publishes a
  policy before its first render, the SQL revision fence returns no rows under
  the old policy. Detecting that publication before rendering would require a
  second revision read; a fresh compile validates again. Later renders do not
  reuse the first render's pin.

### API change shipped in 0.50.0 (documented here)

- `rebac.field_backing.resolve_field_backing` returns
  `tuple[ResolvedFieldBacking, ...]`, including an empty tuple for rejected
  declarations, instead of `ResolvedFieldBacking | None`. Migrate callers to
  iterate the resolved arms and treat an empty tuple as the former `None`.
  The tuple return supports relations with multiple GenericForeignKey targets.

## [0.50.0] - 2026-12-09

For the `resolve_field_backing` tuple-return API change shipped in this release,
see the migration note in the 0.50.1 entry above.

### Security

- Lazy queryset scoping, present since the initial 0.1.0a0 implementation
  (including the first tagged release, 0.1.3), could be bypassed through
  `.query` in releases through 0.42.4 and the 0.50 release candidate. A
  django-cte body, direct SQL compilation, or a REBAC right operand of a plain
  queryset's SQL set operation could return rows outside its actor's scope.
  The query owner now applies scope when its SQL is compiled, including these
  paths, and raises `MissingActorError` without an actor in strict mode.
  Queryset construction remains lazy; django-cte needs no patch or workaround.

- Every release before 0.50 allowed a schema change to remove a declared subject
  type while relationships of that type still existed. Those relationships could
  silently stop counting, widening access through exclusions or restrictions.
  The policy-write owner now refuses, as SpiceDB does, naming the relation,
  subject shape and count. Stored plain types, subject sets (including fixed ids), wildcards,
  caveat bindings and removal of expiration while any expiring tuple remains are
  checked (including expired tuples, intentionally stricter than SpiceDB);
  tuples still covered by another declared shape do not block. GenericForeignKey
  type removal counts declaring rows with the old filters, matching content type
  and a non-NULL object id, including dangling targets. Other live backing kinds
  are not counted by the type-removal guard. Adding any backing also refuses while
  stored tuples remain. No confirmation flag bypasses these rules; remove or move
  the affected tuples/pointers first. Pre-existing undeclared shapes do not block.

- In 0.36.0 through 0.42.4, the experimental bounded walk (off by default) in
  `"prove"` mode could over-grant `held` / `held_many` through a union containing
  a stored relation named `anonymous` or `authenticated`. Positive proofs now
  preserve these built-ins' actor-state meaning. The compiled path never had
  this bug. `sync` never admitted such relations; since 0.42.4, `set_schema`,
  `install_schema` and ORM writes refuse them too, and E029 reports legacy rows.

### Added

- GenericForeignKey-backed relations may name several subject types with
  `// rebac:field={"path":"parent","generic":true}`. Each type must resolve to
  a distinct canonical model with a compatible primary key. Shared local
  filters and target-existence checks apply to every arm; unknown content
  types hold nothing. Compiled scope, point, constant, accessible and
  `held`/`held_many` statements match the complete per-type union in declaration
  order for untagged arrows. `lookup_subjects` may reorder the same statements;
  override-tagged arrows and bare relation references promise equal answers,
  not SQL identity.
- `rebac.W024` warns when an arrow target is absent on some or all subject
  types, for every relation kind. Such types contribute nothing, as in
  SpiceDB; the policy remains valid. Composed installed sources and stored policy
  are checked together, once per relation/target, listing affected permissions.
  `SILENCED_SYSTEM_CHECKS = ["rebac.W024:namespace/type#relation->target"]` silences
  one target. E009 checks the generic marker's model
  fit and refuses multi-hop generic paths. Unmarked multi-type backings remain
  refused by schema validation and `rebac sync`.

### Changed

- PostgreSQL permission scopes in correlated consumer subqueries keep their id
  sets eligible for hashed SubPlans when the operand is a non-null column on a
  base table or inner join. Nullable operands preserve SQL NULL under negation
  and projection; uncorrelated subqueries, top-level scopes, point probes and
  other vendors retain their SQL. Hashing requires the estimated set to fit
  hash memory; above that limit the wrapped form can cost more than a semi-join.
  Permission decisions, fences and identity conversion are unchanged.
- The loader ignores overrides only for a missing target row or local expression
  name (`rebac.W010`). Partial arrows keep restricting on subject types where
  their targets resolve; other arms are empty. Creating an active override or
  re-activating an unapplicable one now refuses with `SchemaError`. Expired
  overrides defer applicability validation until reactivation; malformed syntax
  can still be refused during policy inspection.
- The shared policy-write owner guards `tighten`, `disable` and `recaveat`
  reach through the composed policy, using the shared dispatch graph and memoized
  per-name closures. Losing reach refuses even when a name remains stored, keyed
  by override/type/name. Expired restrictive overrides are guarded too; already
  missing names do not become new losses. Delete an expired row or confirm.
  Adding an arrow subject type without the target is safe.
  The loader owns the shared snapshot, backing and stored-subject decoders. Corrupt
  subjects raise SchemaError, and explicit confirmation permits a repair.
- Sync maps `--allow-stale-overrides` to the owner keyword also exposed by
  `schema_changes(allow_stale_overrides=True)`, replacing its command-local
  comparison. Check and apply have the same refusal, naming each lost reach name.
  W010 lines identify only newly unapplicable rows; stdout still counts
  `Already-stale overrides before sync: N.`. Check prints real apply row messages,
  rolls back and exits non-zero on drift/refusal; acceptance retains
  `OK — no drift.` / `Sync complete.`. `--prune-stale --yes` needs no repeated
  confirmation unless another previously present reached name is removed.
- Check and refusals roll back schema, relationships, ownership, audits and
  generation changes, including a newly created lock row. Caller-managed
  transactions retain earlier writes and remain usable. Check requires a writable
  primary and apply's privileges. Owned ORM writes and `schema_changes()` share
  the guard; raw SQL, historical/unowned queryset deletion and fixture paths
  bypassing the owner, including historical data migrations, are outside it.
  Deleting or expiring an override alone is always permitted. Editing its kind,
  target or expression releases the old arm and validates the new one; other
  unchanged restrictions remain guarded. Target identity survives the release
  shortcut, so deleting and recreating a target in one owner still refuses.
- Package moves under `--force-overwrite` preserve and transfer permission and
  caveat rows, as `--prune-stale` does, retaining override targets.
- W023 and W024 share one installed-source traversal. W024's object prefix and
  narrow silence key are now `namespace/type#relation->target`, e.g.
  `rebac.W024:spec/doc#parent->viewer`. The relation-only key remains an explicit
  wider silence for every target through that relation; the global ID still works.
- `permission_sources()` reports one relation/arrow after replacing per-type
  relations. Review overrides naming retired per-type relations before syncing.
- Generic edges still cannot be retargeted under an actor: delete and recreate
  them. No runtime tuple exporter is added.

- PostgreSQL lifts row-independent fixed-target checks into the existing id-set
  CTEs. Equal SQL and parameters share one definition, as field-arrow target
  sets already did. Bounds, actor bindings, recursion context and override guards
  retain their decisions. SQLite and MySQL keep their existing SQL.
- In compiled scopes, direct stored relations with identical subject shapes and
  expiration handling in one union share a relationship lookup, including inside
  exclusions. Only relations named by one union arm across the program, counting
  every declared polymorphic arrow target, are grouped; shared relations keep
  their own id sets. Each relation retains its own profile pruning and logical identity; recursive
  components, tagged arms, reflexive seeds, built-in names and permission aliases
  stay separate. Row conditions (`REBAC_ROW_SCOPE`) keep one `EXISTS` per relation;
  the optional bounded walk keeps its own proof path.
- PostgreSQL places single-use compiled id sets at their reference, reducing
  planning work from repeated CTE expansion. Candidate identity-conversion fences,
  policy fences and application CTEs retain their definitions. Only model-candidate
  conversions request `MATERIALIZED`; nested conversions and identity bridges
  gain no fence merely for converting identities. Shared targets retain the
  planner's default. Candidate conversion stays fenced in both layouts and for
  ungrouped relations. SQLite and MySQL keep their existing statement assembly.
- PostgreSQL ordinary registry reads join each endpoint once, so identity
  conversion guards read columns instead of repeated scalar probes. Positive
  typed resource points project their known endpoints without another join and
  read unknown subject metadata through bounded scalar primary-key probes. Semi-joins
  reject converted references and unfenced converted sets through equality without
  a second conversion for a NULL test; other plain columns keep `IN` membership
  and reject NULL at the projected
  id set. Materialized candidate sets retain the single guarded projection. Canonical
  validation and the opt-in `REBAC_TRUSTED_IDS` setting are unchanged. Membership
  owns NULL rejection on every vendor.

- **#117: exact generic read pruning.** Queryset scopes omit positive generic
  arms excluded by mandatory literal content-type filters, using already known
  ContentType metadata without another statement. Bounded `held`/`held_many`
  reads use one scope per chunk, narrowed to the union of present declared
  targets; full presence keeps the ordinary scope unchanged. NULL and
  undeclared types retain independent grants; traversed rows and exclusions
  keep their full predicates. Write selection and gates remain unpruned.

### Fixed

- Disabling enforcement preserves requester identity in sync/async HTTP and DRF,
  matching Channels. Actor observers keep pinned or ambient readers and report
  bypass `True`; reads remain unrestricted without additional permission SQL.
- Literal NULL content-type filters recognize Django's related-field `isnull`
  lookup and omit all positive generic target arms while retaining independent
  grants.
- Recursive stored-set seeds and typed resource-point reads retain bounded
  PostgreSQL registry identity probes after empty-table statistics.

### Upgrade notes

- With `REBAC_ENABLED=False`, `ActorMiddleware` now resolves the configured
  requester and resets request-local identity and scopes on exit. DRF identity
  hooks run after authentication; unintegrated views remain anonymous. Remove
  workarounds that install a second requester identity. Code consuming
  `effective_actor()` must use its bypass flag, not a non-None actor, to decide
  whether to scope. Automatic superuser sudo and Zookie transport remain off.
- Upgrade every process before publishing a `"generic"` marker. 0.42.x and
  earlier refuse any stored `"generic"` key, including single-type declarations:
  the entire schema load and every read fail.
- Sync refuses removal of a stored subject shape unless every affected tuple
  remains covered by another shape. Dropping `with expiration` refuses while
  any expiring tuples exist, expired or not. The refusal reports total and
  already-expired counts; delete them or use `--prune-stale --yes` to retire them.
  This is intentionally stricter than SpiceDB, which accepts expired-only tuples
  and then treats them as live. Deletion before migration prevents different
  access decisions. Non-expiring tuples are preserved by expiration retirement.
- Removing a multi-type generic arm or changing a single-type GFK's subject
  refuses while filtered declaring rows still point at that type. Clear or move
  the pointers first; no flag bypasses this protection.
- Adding a backing to a stored relation requires deleting its tuples first, or
  using `--prune-stale --yes` to retire them in the same transaction. Check trials
  roll these deletions back.
- `--force-overwrite` no longer deletes a relation or definition whose tuples
  remain. Use `--prune-stale` or delete those tuples first.
- Editing an override's kind, target or expression intentionally replaces its
  restriction, like deletion plus creation; active replacements must be applicable.
  Admin form and queryset edits retain the row's provenance.
- `rebac sync --check` now needs a writable primary connection and apply's
  privileges: it performs the real write in a savepoint and rolls it back.
  `Schema*` model signals still fire for writes that emit them; defer external
  side effects with `transaction.on_commit()`. Final-validation errors from
  check and apply are reported as `CommandError`.
- Review restrictive overrides before retiring names. Confirm an intentional
  loss with `--allow-stale-overrides` or the outermost
  `schema_changes(allow_stale_overrides=True)` block.
- Expired restrictive overrides remain guarded against later policy changes.
  Delete them or explicitly confirm losing their previously present reach.
- PostgreSQL single-use id-set placement and the candidate-only conversion fence
  change SQL text and frozen query/plan fingerprints, without changing answers.

## [0.42.4] — 2026-12-08

### Security

- **#106: exclusion could admit rows that point checks denied.** A flattened
  self foreign key to a nullable unique `to_field` omitted the row's own base
  when the target was NULL. Under `safe = viewer - blocked`, that omission
  could remove a ban and widen list reads. The row now participates in its own
  base, so unions and exclusions agree with point checks and SpiceDB, with or
  without parents and evaluator scopes.
- `rebac migrate-storage` refuses a non-empty destination unless `--replace`
  is explicit. An old destination could retain revoked grants when copied back.
  Replacement deletes destination rows and copies in one transaction, on the
  selected `--database`, with exact `dst_after == src_count` verification. Any
  failure rolls back the entire copy. An empty source cannot replace a populated
  destination; the command refuses instead of deleting its grants. Stop writes
  throughout the cutover.

### Fixed

- `rebac.E031` diagnoses an empty configured relationship table beside a
  populated alternate, on explicitly selected or routed aliases. Startup probes
  defer pending rebac migrations and unavailable stores. A write-path guard also
  raises `ImproperlyConfigured` before the first relationship write per process,
  layout and alias, so unchecked provisioning cannot turn E031 into a warning by
  inserting install-tier grants. Successful two-query probes are cached.
- `rebac.W005` now warns for registry storage, removed in 1.0. Denormalized is
  the default and recommended layout. This supersedes older registry advice and
  index-density claims. W022 warns that two populated tables can differ and the
  configured one may be stale or partial. Hints describe `--replace` and cleanup.
- The storage-copy command defers storage diagnostics and stored-policy E029/E016
  together, so simultaneous policy and layout problems can be repaired in order.
  It preserves unrelated checks. `--database` targets the alias named by E031.
- `rebac.skeleton.export` preserves backing columns in exported benchmark
  stand-ins: inherited fields stay with their owning table, and primary-key,
  generic-FK, subject-identity and lineage dependencies survive the round trip.
  Its regression test now runs in `bench-smoke`, including the release CI job.
- `rebac.W023` warns about identifiers SpiceDB 1.57.1 refuses, naming the broken
  rule. `rebac check`, `rebac sync --check` and `rebac build-zed` also print it
  through `call_command`. Parsing retains 0.42.3's acceptance, including
  `hr/employee`; previously refused syntax and reserved-word positions stay refused.

### Validation changes

- Relations colliding with built-in subject references (`anonymous`,
  `authenticated`) are refused by source validation, `set_schema` and ORM writes.
  **Already-stored policies that previously loaded now produce E029 at check
  time.** They remain loadable for runtime permission checks in this patch release,
  preserving their prior behavior until repaired. Expressions still treat these
  names as built-in actor tests; a relation cannot safely redefine them.
  Existing collisions do not disable compile validation of subsequent ORM edits,
  and edits cannot introduce additional built-in collisions.

### Upgrading

- Pin existing deployments to their populated layout before changing a framework
  default, or copy first. Stop relationship writes and deletes **before** copying;
  keep them stopped until every process uses the new setting. Run
  `rebac migrate-storage --to denormalized --database <alias>` before provisioning
  or grant loading. A non-empty destination requires `--replace`, which deletes
  its rows; `--dry-run --replace` previews counts without writes.
- E031 blocks `check`, `migrate`, `runserver`, `rebac sync` and other commands
  that run Django checks. WSGI/ASGI startup does not run them, and `call_command`
  normally skips them; the relationship write guard still applies. The repair
  command `rebac migrate-storage` brackets E031/W022 and stored E029/E016, so repair
  storage first and then policy. Ordinary schema migrations can run with
  `migrate --skip-checks`, but this does not authorize writing grants into the
  wrong layout.
- `rebac` subcommands run database-tagged checks for their database alias, as
  `migrate` does. `rebac sync --force-overwrite --yes` and `migrate-storage` defer
  stored-policy E016 so repair remains possible; unrelated checks still run.
- The old tuple table remains populated after copying, so W022 remains until
  cleanup. After verifying and backing up a registry-to-denormalized cutover,
  run `RelationshipRegistry.objects.using("<alias>").all().delete()` (import
  from `rebac.models`); clear `Relationship` instead for the reverse direction.
  Keep both managed tables and do not delete `RebacResource` identities instead.
- W005 and W023 cause `check --fail-level WARNING` to fail, as does W022.
  The 0.42.3 W005 hint suggested silencing that ID for denormalized deployments;
  a retained silence now hides registry's deprecation. Review `SILENCED_SYSTEM_CHECKS`.
- For stored built-in collisions, delete or rename the colliding `SchemaRelation`
  rows, migrate their tuples and review expressions using the name. Alternatively,
  correct the sources and use `rebac sync --force-overwrite --yes`: it overwrites
  admin-edited baseline rows and deletes every stale row in the selected packages,
  including unmanaged relations and permissions. Review that scope first. Plain
  sync can preserve these edits and leave E029 unresolved.
- W023 does not stop local policies or rename data. SpiceDB refuses those names
  in exported schemas. Before a future release refuses them, migrate declarations,
  references and stored relationship type/relation names together, including
  subject references. Renaming `hr/employee` needs a data migration, not just a
  policy-file edit.

## [0.42.3] — 2026-12-08

### Fixed

- MySQL and MariaDB relationship writes and exact deletes omit redundant
  `LIMIT 1` on complete unique-key probes when Django reports sliced `IN`
  subqueries unsupported, avoiding error 1235. Registry identity cleanup uses
  the same probe owner. PostgreSQL and SQLite retain their statement shapes.
- MariaDB captures use its supported binary collation and omit unsupported
  `FOR UPDATE OF`, including lineage validation. MariaDB remains untested.
- MySQL identity captures use complete unique-key equalities instead of
  self-subquery membership scans. Wide permission scopes use the existing
  bounded in-place assembly to avoid CTE expansion error 4169.
- Inline permission scopes in MySQL UPDATE and DELETE select a distinct,
  materialized id set, avoiding target-table self-reference error 1093.
- MySQL recursive CTEs carry a statement-local `SET_VAR` hint so the server's
  default 1,000-iteration cap cannot truncate the library's fixed-point or
  depth-bounded walks (error 3636). No session or server setting changes.
- MySQL identity columns use NO PAD binary collation: case, accent and
  trailing-space variants no longer alias in checks, TOUCH, exact delete or registry interning. Grants
  for a different spelling produce their own tuple and audit event.

### Added

- MySQL 8.4 is a specification vendor, with same-vendor and SQLite second
  databases. `make spec-mysql` runs it locally; nightly runs the whole suite
  on both denormalized and registry layouts. PR lanes are unchanged.
- `rebac.E025` requires NO PAD binary MySQL identity columns. Both `spec-mysql`
  and `test-release` check the MySQL URL and driver before starting the suite.

### Upgrading

- The 0.42.1 sliced-subquery write limitation no longer applies. The binary
  lock acquisition order and capture-index plan guarantees still apply only
  to PostgreSQL. InnoDB locks in scan order; applications must retry a
  transaction selected as a deadlock victim. MariaDB is untested.
- Migration `0014_mysql_identity_collations` changes the wire type/id/relation
  columns of both relationship layouts and `RebacResource` to
  `utf8mb4_0900_bin` on MySQL, or `utf8mb4_nopad_bin` on MariaDB. Other vendors
  and migration state are unchanged; reversing it retains these collations.
  **Each of its three ALTER statements copies that table and blocks writes
  while it runs.** Plan a maintenance window for large stores.
- MySQL's default collations are always unsuitable for wire identities.
  E025 defers while 0014 is pending on an alias the rebac app can migrate, so
  run `python manage.py migrate rebac --database default` with checks enabled.
  Then run `python manage.py check --database default` and confirm E025 is
  absent. Repeat for each routed relationship database. After the migration
  is recorded, E025 always refuses columns left with a default collation;
  PAD SPACE binary collations such as `utf8mb4_bin` are refused too.

The migration executes these statements on MySQL (on MariaDB, replace every
`utf8mb4_0900_bin` with `utf8mb4_nopad_bin`):

```sql
ALTER TABLE `rebac_relationship`
  MODIFY `resource_type` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `resource_id` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `relation` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `subject_type` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `subject_id` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `optional_subject_relation` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin;
ALTER TABLE `rebac_relationshipregistry`
  MODIFY `relation` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `optional_subject_relation` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin;
ALTER TABLE `rebac_rebacresource`
  MODIFY `resource_type` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin,
  MODIFY `resource_id` varchar(64) NOT NULL COLLATE utf8mb4_0900_bin;
```

Operators who prefer an online schema-change tool can apply these column
changes with that tool **before** running Django's migration, using its
procedure for these tables and their indexes and foreign keys. Once all three
tables have the required collations, run
`python manage.py migrate rebac 0014 --database default --fake`, then
`python manage.py check --database default`. Keep checks enabled: E025 defers
the pending migration and verifies the columns after it is recorded. If 0014
was already recorded, repair with the statements above and run the check.
For aliases where the router disallows rebac migrations, apply the statements
where their schema is managed; E025 gives one ALTER per affected table,
covering only its unsafe identity columns. The check asks the server whether
`'a'` equals `'a '` under each actual collation, using the same comparison on
MySQL and MariaDB. If inspection fails, E025 reports that error without repair
DDL. MariaDB remains untested.

Migration 0014 cannot split identities already merged under the old collation
or recover spellings discarded by a previous TOUCH. Stores accepting
user-supplied ids should compare their stored grants, byte for byte, with the
authoritative application identity and grant inventory, using audit history
where available to reconstruct intended grants. The surviving relationship
rows alone cannot reveal every lost spelling; restore those grants from their
source after migrating.

## [0.42.2] — 2026-12-06

### Added

- Lineage-backed relations read ancestors-or-self from a maintained path with
  scope equality, a portable indexed range and exact prefix residuals, without
  a recursive permission depth bound. Candidate projection and all existing
  query and schema function signatures retain their shapes.
- Owned writes validate identity segments, parent paths and scope consistency,
  including under sudo, system context and disabled enforcement. Actor moves
  use the existing database-computed backed-edge gate, including expressions
  and bulk updates; partial and deferred saves decide only written columns.
- `rebac lineage --check` checks adoption data with the same row predicate in
  bounded batches.

### Fixed

- Registry permission reads omit wire type/id rechecks when a complete unique
  identity probe already implies them. Removing redundant correlated identity
  subqueries makes these statements narrower without changing decisions.
- Embedded permission predicates share each distinct schema revision/deadline
  fence as one definition per statement. Kept predicates retain their own
  fail-closed fence when reused alone or alongside a different policy snapshot.
  On SQLite 3.54 and later, fences always read the generation table directly,
  including in plain roots, aggregates and writes, so they never introduce a
  late fence CTE reference. Id-set expansion retains its existing limits.

### Upgrading

- **Declaring:** use `// rebac:lineage={"parent":"parent","path":"path","scope":["drive"],"width":12}`.
  Width is mandatory; optional `segment` names an integer field and defaults
  to identity. The former encoding object and unencoded mode are removed.
- **Path rules:** empty paths hold only themselves and are allowed on any
  write. Otherwise a path is the parent's path (or `/` for a root) plus the
  row's zero-padded segment and `/`; scope must match the parent. Moves rewrite
  the subtree paths, scope and moved row's parent in one `update()` call;
  key batches commit together and validate after the last write. Every
  statement must leave the rows it writes, and their children, valid: when
  materializing paths over several statements, write parents first. Invalid
  writes roll back; a `SET_NULL` parent delete fails closed while it would leave
  stale children. Use `LineageBinding.path_validator()` for early form validation.
- **Before adopting:** run `rebac lineage <type> --binding='<declaration JSON>' --check`.
  Run `check --database=<alias>` for the collation probe. Address manager,
  parent-delete and uniqueness checks before enabling lineage on existing data.
- **Backing kinds:** `Relation.backing` may now be `LineageBinding`
  (`Backing | None`, exported by `rebac.schema`). Dispatch on backing kinds
  must handle lineage; schema function signatures are unchanged.
- **Dependency output:** for lineage types, `relation_dependencies` and `permissions_reaching_relation` now include the relations lineage arrow targets read on the row itself; output is unchanged for policies without lineage.
- **Materialization:** empty-path rows grant only their direct relations.
  Allocate explicit identities or materialize under `system_context()`/`sudo()`
  in the same transaction as the checked create.
- **Downgrading:** older parsers silently ignore `rebac:lineage`. Before
  downgrading, remove the relation and its arrows from sources and run `rebac sync`.
- The [0.42.1 MySQL and MariaDB write limitations](#0421--2026-12-06) still apply.
  Fence and id-set CTEs are nested inside UPDATE and DELETE subqueries; this shape is untested on MySQL.

## [0.42.1] — 2026-12-06

### Fixed

- **Bulk relationship writes no longer go quadratic on PostgreSQL when
  statistics say the tables are empty (#113).** This happened after a table was
  emptied and autovacuum analyzed it: each batch of a large write then scanned
  the whole relationship table. Writes, TOUCH, revoke and cleanup now probe
  complete identity keys whatever the statistics say. Locks keep their binary
  identity order: existing rows are locked in batches of 100 before any insert.
  Two writers whose batches overlap therefore still serialize instead of failing
  on the unique constraint.
- Registry permission checks that start from a nested group (lower-bound seeds
  and point reads) look up identities by key under the same stale statistics. A
  2,000-member nested check went from 5.4 s to 0.2 s in the reproduction.
- `EXPLAIN` guards now cover writes, cleanup, caveat candidates and nested
  lower-bound reads, starting from emptied and analyzed tables.

### Known cost

- PostgreSQL registry TOUCH builds more queries per batch. Two alternating
  local measurements of 10,000 tuples averaged 1.3× the elapsed time of 0.42.0.
  Write and cleanup are on par, and statement counts are lower. SQLite write
  and TOUCH are within 1.1× of 0.42.0 on both layouts.

### Upgrading

- Migration **0013** adds one capture index to each relationship layout.
  - **Cost:** budget index build time and disk space. The index adds write
    maintenance, and the existing unique constraints stay.
  - **Locking:** ordinary index creation blocks writers until the migration
    commits. On large PostgreSQL tables, an operator can build the same index
    with `AddIndexConcurrently` in a non-atomic migration instead.
- MariaDB has no expression indexes: Django skips these with `models.W043`, and
  the plan guarantee covers PostgreSQL only.
- **MySQL and MariaDB writes are untested in this release.** The test suite
  runs on PostgreSQL and SQLite; the MySQL job checks only schema generation.
  Exact deletes and the non-PostgreSQL lock pass now use
  `pk IN ((SELECT … LIMIT 1), …)`, which MySQL may reject (error 1235). On
  InnoDB, `FOR UPDATE` locks rows in scan order, so the binary lock-order
  guarantee holds on PostgreSQL only. Test writes on a staging database before
  upgrading a MySQL deployment.

## [0.42.0] — 2026-12-05

### Breaking / Upgrading

Upgrade in this order. Run **steps 1–3 on 0.41.4** before upgrading; that
preparation can be done without an outage. **Steps 4–7 ship in the same deploy
as step 8**, because they use APIs introduced in 0.42.0. The DRF identity
permission configuration in step 5 is required in that deploy: identified DRF
views remain anonymous until it runs. The database migrations require maintenance.

1. **Prepare backed-edge write permissions on 0.41.4.** For each declaring
   resource type with permissions, prepare the relations or roles that a
   permission literally named `write` will use. Populate their grants on the
   affected rows for actors that delete, re-parent or relink them, and update
   callers to pin the intended actor or use administrative `sudo(reason=...)`.
   Then publish `permission write` and sync, before upgrading: adding `write`
   already enables the existing backed-edge gates on 0.41.4, so its grants and
   callers must be ready first. `edit` or `update` does not substitute for `write`.
   Types with no permissions, third-party queryset writes and raw SQL remain
   outside these gates. Library-owned deletes collect in Python the rows a gate
   reads (resource, subject and watched rows, M2M rows whose owner stays,
   `DB_CASCADE` rows into those) and leave the rest to Django's fast delete or
   `DB_CASCADE`; measure large deletions before deployment. A watched
   `DB_SET_DEFAULT`, or a third-party delete whose `DB_CASCADE` would remove
   resource or watched rows, is refused while dependants exist: change those rows
   through the ORM first, or use an explicit administrative sudo scope.
   - **Deletes from third-party rows:** a delete started at User, Group, a
     `REBAC_TRACKED_MODELS` row or any model a foreign key with a value-writing
     `on_delete` points at (a `@rebac_subject` model included) is refused,
     unless under `sudo()`, while a dependant's watched foreign key has
     `on_delete=SET(callable)` (Django's sentinel-user pattern), `SET_DEFAULT`
     with a callable default, or a custom handler; `SET_DEFAULT` with a
     constant default there needs `write` as an update to that default. Such a
     delete also needs `write` on each remaining resource whose M2M rows it
     removes, as an owned delete does.
   - **Base-manager `bulk_create()`** of a `RebacMixin` model checks the backed
     edges of the rows it inserts, under the ambient actor, and refuses an upsert
     whose `update_fields` name a watched column unless under `sudo()`.
   - **Pins over an ambient `sudo()`:** GenericRelation `add()`, `remove()`,
     `clear()` and `set()` run as the instance's pinned actor, as reverse FK
     managers do, and a pinned M2M related-manager call runs without the ambient
     `sudo()`: writes a consumer's `m2m_changed` receiver makes during it are
     checked as the pinned actor's. Consumer `pre_delete` and `post_delete`
     receivers of an owned delete run as the delete's actor, without an ambient
     `sudo()`.
2. **Repair schemas on 0.41.4.** Declare every referenced subject type, including
   `auth/user` and `auth/group` when used. Undefined types, cross-type
   wildcard-bearing subject sets and wildcard arrow sources are now refused;
   `rebac.E029` reports refused stored schemas. Replace a wildcard-bearing
   `relation viewer: group#member` without interrupting access:

   - Add `relation grp: group`, keep `viewer`, and set
     `permission read = viewer + grp->member`; run `manage.py rebac sync`.
   - Rewrite each `X#viewer@group:G#member` tuple as `X#grp@group:G`. The union
     preserves access while tuples move. Coordinate writers to use `grp`.
   - Remove `viewer`, set `permission read = grp->member`, and sync again.

   Apply equivalent staged rewrites to every affected permission. Sync does not
   rewrite relationship data. Run it without `--skip-checks`; admin-edited rows
   require the documented `--force-overwrite` workflow.
3. **Rename unbindable caveat parameters before upgrading.** Names such as
   `google` are refused at schema load. Update the parameter declaration, CEL
   expression, pinned relationship context and context supplied by callers.
   For live traffic, introduce a replacement caveat with the new name, move its
   relationships and callers, then remove the old caveat. Partial contexts now
   short-circuit decided branches and report only remaining missing inputs;
   former CONDITIONAL answers may become HAS or NO. Pinned context still wins.
   Rename parameters named with CEL reserved words (`true`, `false`, `null`,
   `in` and the rest of CEL's reserved list) the same way. The caveats extra now
   requires `cel-python>=0.5,<0.6`: 0.4 can grant when a macro operand errors,
   and the upper bound protects the evaluator internals the library uses. Typed
   JSON inputs are checked recursively; bytes require base64 and timestamps RFC
   3339. Numeric range and sub-microsecond precision refusals are documented
   divergences.
4. **Update subject-lookup consumers.** `lookup_subjects()` returns
   `WildcardSubject(subject_type, excluded)` instead of bare wildcard
   `SubjectRef` values. Use `covers(subject)` for concrete membership and inspect
   explicit `SubjectRef` entries for qualified actors. Wildcard classes never
   cover qualified actors, including the class enumerated for `authenticated`;
   check `authenticated` directly for a qualified actor.
5. **Configure HTTP identity.** Add `rebac.drf.RebacIdentity` to
   `REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"]`, keeping existing admission
   permissions, or use `RebacPermission` for action/object checks. Explicit view
   permission lists must include one too. Identified DRF views stay anonymous
   until their permission hook installs the configured resolver's authenticated
   identity; views without either permission receive `rebac.W018`. API keys and
   grants retain their scope. Custom resolvers must use DRF authentication,
   not substitute session/cookie identity.
   All requests, including ordinary Django requests, start anonymous with no sudo
   until `process_view`. Inner middleware and unresolved error handlers now use
   anonymous policy even in non-strict mode, instead of unscoped reads. At
   `process_view`, ordinary Django views, including admin, bound methods,
   partials and functions with `*args`/`**kwargs`, retain their configured identity
   and own-subject superuser bypass. Explicit queryset actors remain scoped.
   Preserve DRF wrapper metadata with `functools.wraps` or expose its `cls` /
   `view_class`: forwarding through an arbitrary object's attribute or a dict,
   or choosing a target dynamically, cannot be detected reliably. Such hidden
   targets use the Django session identity, including its superuser bypass,
   before a DRF identity hook runs, and W018 cannot report them. Review custom
   forwarding views before deployment. Streaming after middleware exit needs an
   explicit actor.
6. **Configure MCP identity.** Authenticated ambient transport identity takes
   precedence over a custom resolver. Anonymous context permits the resolver to
   run and is retained if it declines. Client metadata is ignored by default.
   Applications using verified, server-stamped metadata must explicitly configure
   `metadata_actor_resolver`; never opt in for unverified client metadata.
7. **Prepare relationship writers and audit routing.** Caveats and expiry are
   mutable metadata: TOUCH replaces them; exact revoke ignores them. Non-empty
   revoke `caveat_name`/`--caveat` is deprecated and warns. Duplicate batch
   identities and non-canonical model-backed resource/subject IDs are refused.
   Transactional mutations and their audit events commit together.
   `PermissionAuditEvent` and each transactional owner must route to the same
   database; prepare router configuration for the new `rebac.E030` check.
   Object cleanup now captures removed tuple metadata and writes one audit row
   per tuple in that transaction. Deleting an object named by 10,000 registry
   tuples measured about 0.5 seconds / 50 statements on PostgreSQL 16, versus
   0.005 seconds / 7 statements on 0.41.4, which did not audit cleanup.
   This additional work is required by the transactional audit correction.
   **Opt in to bypass audit rows if required.** Library-generated `sudo.bypass`
   rows are now off by default. Deployments that rely on them must set
   `REBAC_AUDIT_BYPASSES = True` in this deploy. The setting is read whenever a
   bypass would emit a row, through the settings proxy, not frozen at startup.
   Other audit kinds, reasons and bypass authorization are unchanged. Existing
   rows are untouched and may be pruned under the deployment's retention policy,
   for example
   `PermissionAuditEvent.objects.filter(kind="sudo.bypass", occurred_at__lt=cutoff).delete()`.
   Set `REBAC_AUDIT_ENABLED = False` to turn the library's audit trail off
   entirely, including relationship, cleanup, policy, bypass and denial rows.
8. **Back up, stop relationship writers, upgrade and migrate.** Migration 0011
   collapses duplicate identities, retaining the highest write witness (highest
   primary key on ties), then replaces the unique constraints. This can narrow
   access, including replacing an unconditional row with a conditional one.
   WARNING logs identify retained and removed row IDs; full removed records,
   including potentially sensitive caveat context, appear only at DEBUG. If
   needed, securely retain that debug log alongside the backup. Migration 0012
   adds audit actor/origin fields and audit kinds. Allow time for both migrations'
   table/constraint DDL; PostgreSQL takes exclusive locks until each migration
   commits. Reverse migration cannot restore collapsed data; restoration requires
   the backup.
9. **Check before resuming service.** Run `manage.py check` and
   `manage.py rebac unset-ids --noncanonical --check` after migrating. Resolve
   E029 schema and E030 audit-routing errors before resuming writers. Trusted-ID
   behavior on malformed storage depends on the read mechanisms.

### Corrected contract

- Relationship layout querysets own stored closures' entering step through
  `wire_entering()`, selected by `active_relationship_model()`. Lower bounds
  and denormalized upper bounds preserve SQLite's typed composite-index lookup.
  Registry upper bounds join native identity keys and the subject relation,
  reusing the frontier's subject identity through the layout's wire projection.
  A resource-type planner fence prevents broad identity scans on cold deep
  chains; SQLite also fences expiry to avoid starting each hop from the expiry
  index's broad NULL range. Equal lower and upper relation bounds preserve
  SQLite's composite frontier probe in embedded listings, avoiding automatic
  indexes that omit the subject key. Relation and subject-relation predicates
  remain indexable, avoiding per-hop scans of unrelated grants naming a group.
  Singleton upper bounds keep the frontier's fixed type explicit for indexed
  caveat-subject lookups. Neither bound materializes all edges for repeated scans.
- Singleton lower-bound closures omit the redundant type/relation filter on their
  result: their seeds and edges already fix both columns. This preserves
  PostgreSQL's row estimate and the single membership-CTE scan in selective
  child scopes. Upper bounds retain the filter to keep exclusion
  listings on indexed banned-tuple probes. Multi-relation components still
  select the requested type and relation. Retained plan guards cover recursive
  edge rescans, empty registry closures with small table estimates, cold and
  analyzed 3,000-group conditional chains, incoming grants with unrelated
  relations or qualifiers, and SQLite's frontier-driven index lookup in both
  layouts. The empty-registry guard fails within a local statement timeout.
- Factored repeated identity fields in relationship audit snapshots. A batch
  granting one resource to many subjects uses a bounded subject-id set for
  each otherwise identical identity, retaining exact tuple matches, binary
  lock order, stored TOUCH metadata, model save signals and transactional audits.
  Registry identity resolution similarly groups requested ids by type, avoiding
  a large disjunction without admitting unrequested type/id pairs.
- Refreshed the eight PostgreSQL 16 timeout SQL and plan fingerprints for typed
  recursive joins. Parameters and indexes are unchanged. The registry recursive
  step replaces a hash join with a work-table-first nested loop; the enclosing
  timeout plans are unchanged apart from generated CTE names. Migration 0011's
  corrected unique index remains in the registry plans.
- `REBAC_AUDIT_BYPASSES` controls all library-generated bypass rows, off by
  default. Off adds no audit statement; on retains the existing actor/origin,
  transaction and deduplication behavior. Malformed values read as `True` and
  report `rebac.E028`, following the rule for audit settings.
- View detection ignores unreadable closure cells and inspects only wrapper
  metadata and direct references, so an ordinary view's helpers cannot make it
  DRF. Checks and requests share a cache per callback, avoiding repeated
  introspection. Hidden targets behind object attributes, dicts or helper bodies
  still need explicit wrapper metadata.
- Bulk checks share caveat preparation across the chunk's actors for each
  permission and context, while excluding caveats unrelated to those actors.
- Documented the fail-closed dynamic-number comparison difference from SpiceDB:
  use double literals such as `1.0` with `any`, `map<any>` and `list<any>`.
- Ordinary Django views, including admin, bound methods, partials and variadic
  callbacks, retain their configured identity at `process_view`. Identified DRF
  wrappers stay anonymous until their identity permission runs; W018 reports
  missing identity permissions without warning on ordinary Django views.
- Residual caveat evaluation refuses after 100,000 nonterminal diagram nodes or
  200,000 distinct uncached Boolean reductions with `PermissionDepthExceeded`.
  Ordinary row counts do not consume the budget; independently caveated data
  written by others on a reached path can. Point, bulk and preflight checks raise;
  enumeration keeps the definite lower bound and DRF object checks deny (403).
  Full and partial contexts use the same evaluator, including macro errors.
- A write never widens what anyone can do (invariant 5d, proposal 0011). A
  delete an owner collects (a `RebacMixin` or `RebacTrackedMixin` instance,
  queryset or base manager) checks `write` on the declaring rows of every edge
  its collection changes, under the delete's own actor, for every Django and
  database-level `on_delete`; a delete started at a third-party tracked row,
  or at any model a foreign key with a value-writing `on_delete` points at,
  is checked once for its whole collection, under the ambient actor. A
  reverse FK `add(bulk=True)` checks the moved row; reverse FK and
  GenericRelation managers use their instance's pin over an ambient `sudo()`;
  through-model instances, both through managers, and base-manager updates
  and `bulk_create()` of watched columns are gated; a multi-table child's
  writes are gated on its parent. Not gated, as documented: types with no
  permissions, third-party models' queryset `update()`, `bulk_create()` and
  `bulk_update()`, raw SQL, and the `DB_CASCADE` and M2M rows of a delete
  that starts at a model with no delete receiver and collects no row with one.
- A delete no owner collects runs each `SET()` callable and callable default
  once: the gate's second collection applies only `CASCADE` and `DB_CASCADE`.
- A third-party delete is gated once per collection, not once per dependant:
  deleting a user with 500 tracked dependants takes 47 statements instead of
  3,035.
- A delete collects in Python only the rows a gate or the removal of a deleted
  subject's tuples reads, and leaves any other row to Django's fast delete or
  `DB_CASCADE`: deleting a post with 20,000 unread M2M rows takes 17
  statements instead of 218. The remaining cost: rows a gate reads (resource,
  subject and watched rows, M2M rows whose owner stays, `DB_CASCADE` rows into
  those) are loaded and deleted by key, 100 to a statement.
- A multi-table child's `delete(keep_parents=True)` is checked for the columns
  of its own table only.
- An expression assigned to a watched column is decided on the value the
  database computes for each row, and that value is written (proposal 0013):
  any `Case` is accepted and decided on its result. Write-expression guards
  read the resolved expression, so literal SQL in a `When` or behind an
  annotation is refused on models with gated fields.
- Missing parameters named like CEL built-ins remain unknown. Map and list values
  are converted recursively to CEL values, fixing map field-presence checks.
- `any` inputs become CEL values, fixing false allows from map presence checks.
  CEL environment creation preserves the application's recursion limit.
- Irrelevant caveated subject sets and arrow targets are filtered together before
  residual reduction. Caveat preparation is scoped to actor-relevant rows; large
  decided key sets no longer overflow SQL parameter limits.
- Candidate preflight carries wildcard constraint semantics through subject sets
  and arrows, including exclusions and the right side of intersections.
- Self-FK cycles retain their documented depth refusal with every read mechanism.
  Point and bulk denials for unknown subject types include a diagnostic reason.
- Subject-set actors hold their own declared relation or permission on their own object on
  every permission path, including arrows and exclusions. Subject lookup also
  returns that reflexive subject set without requiring a tuple.
- `lookup_subjects` returns the new public `WildcardSubject(subject_type, excluded)` for
  wildcard classes, preserving exclusions through subtraction and intersection.
  Concrete identities and subject sets remain `SubjectRef`. This changes the
  result type for callers that previously compared wildcard entries directly
  with `SubjectRef`. `authenticated` enumerates a class for any requested type
  except the anonymous type; `anonymous` enumerates its canonical singleton.
- Schema validation refuses cross-type inclusion of wildcard-bearing subject
  sets (same-type references remain allowed), undefined subject types after app
  schemas are assembled, and
  arrows over wildcard relations, matching SpiceDB. Sync, check and build-zed
  refuse these sources; the new `rebac.E029` system check reports source errors.
- Stored subject-set membership follows a typed fixed-point closure across an
  entire relation component, including multiple types and external subject-set
  seeds. These components are exact beyond `REBAC_DEPTH_LIMIT`. `rebac.E016` now accepts
  nonlinear nested-group components. Conditional checks use an iterative fixed
  point: diamonds do not expand paths and deep chains do not exhaust Python's
  stack. Wildcard reach validation is memoized too.
- A wildcard grant excludes qualified actors, following LookupResources. The
  right intersection operand and excluded expressions cover them as Check does;
  the left intersection operand remains a grant. Subject lookup also respects
  LookupSubjects' narrower qualified-wildcard rule and removes every Check denial.
- Expiration modifiers are accepted on alternatives before `|`.
- Create admission defers to the candidate model save gate, allowing creation in
  an authorized empty parent. Requests begin anonymous; once the view or DRF
  permission hook installs an identity, it persists through rendering, response
  middleware and error handling until middleware exit.
- Audited object cleanup and schema retirement delete captured relationship IDs
  in bounded batches. Overlapping relationship TOUCH batches acquire snapshot
  locks and choose batches in the same binary relationship-identity order,
  independent of the database's locale collation.
- Registered `@rebac_subject` Django models supply identity mappings for canonical subject validation, reverse subject lookup and permission read compilation.
- Every explicit `rebac sync` publishes a fresh revision, including unchanged syncs. Only policy row changes emit `schema.sync`.

### Added

- `REBAC_AUDIT_ENABLED = True` is the master switch for the complete audit trail.
  Setting it to `False` suppresses every event, including explicit public
  emissions, bypasses and denials, and skips audit-only metadata capture.
  Permissions, write gates, relationship lock order and save signals are unchanged:
  cleanup and relationship deletes keep the ordered lock read and bounded deletion
  of the captured keys, so they cannot deadlock against a concurrent TOUCH.
  Existing rows are untouched. The switch is read once per owning operation, and
  again for deferred commit callbacks. `rebac.E030` is inapplicable while off;
  `rebac.W019` names enabled bypass/denial audit switches that therefore have no
  effect. Malformed values read as `True` and report `rebac.E028`. With audit off,
  cleanup of 10,000 tuples issues 42 statements instead of 52 on PostgreSQL 16
  registry with client binding (40 instead of 50 on SQLite denormalized), and
  TOUCH of 1,000 tuples 2,024 instead of 2,035 (2,013 instead of 2,024), none of
  them audit statements. These counts include transaction statements; the
  approximate cleanup figure under "Breaking / Upgrading" does not.
- `rebac.field_visibility.omitted_fields()` lets serializers inspect omitted fields.
- Audit events record decided and ambient actors and cover relationship metadata
  changes, override updates, identity cleanup, policy writes and sync retirement.

### Known issue

- On PostgreSQL, a bulk relationship write in one transaction can become quadratic
  when the planner's statistics say the relationship tables are empty
  (`reltuples = 0` after an `ANALYZE` of the emptied tables), and some
  lower-bound reads slow down under the same statistics. Answers are correct.
  See issue #113; the fix targets 0.42.1. The case at risk is a large write in
  one transaction into tables that were already analyzed while empty, for example
  by autovacuum after a committed delete. Until the fix, `ANALYZE` the
  relationship tables once the first few thousand relationships are written;
  inside the same transaction is fine, as it counts that transaction's own rows.

Fixed in **0.42.1**.

## [0.41.4] — 2026-12-03

### Added

- **`REBAC_CHECK_ROW_SCOPE`, experimental and default off.** An eligible concrete single check can
  use the existing model-row scope's inherited choices and reach answers after its own witness.
  An executed scope yes authorizes; every miss follows the ordinary point decision, preserving its
  denials, caveat results and depth errors. Bulk checks stay unchanged. Held checks can issue smaller
  statements; denied checks pay the extra preparation and attempt, so measure both before enabling.
  Explicit consistency and uncommitted relationship writes keep the exact ordinary path. An answer
  that only repeats the root's own witness does not trigger an attempt; a returned native identity
  must equal the candidate's. Eligible checks inherit `held`'s identity support (`rebac.E014` for an
  unsupported identity) and the row scope's stored-id trust under `REBAC_TRUSTED_IDS`.

## [0.41.3] — 2026-12-03

### Added

- **`REBAC_EVEN_EXCLUSION_FACTS`, experimental and default off.** Existing actor profiles and reach
  answers can shorten lower-bound permissions under even policy exclusions. Correct facts preserve
  rows; stale facts only narrow them. Upper-bound convergence forms retain fact-free inputs, and
  additional reach questions can cost another preparation statement. Statements and planning get
  smaller; execution is not uniformly faster (see proposal 0027's benchmark), so measure on your
  own rows before enabling.

### Fixed

- **Keep advisory witnesses out of recursive convergence calculations.** A stale inherited positive
  could change an upper-bound convergence test and admit a row the ordinary depth-cut read denied.
  Own folds and inherited witnesses are now gated inside convergence independently of
  `REBAC_EVEN_EXCLUSION_FACTS`. With a stale witness such a read can now return fewer or more rows
  than before, always those of the read made with no witness; with correct witnesses rows do not
  change. This is the only default-path change: legacy profile omissions in
  point checks, including their upper statements, retain their previous SQL and statement counts.

### Changed

- **Prune reach questions after positive inherited witnesses.** With `REBAC_CONSTANT_ARM_REACH`
  enabled, discovery walks only the constant arms a witnessed target will compile, preserving questions
  inside those arms and along other paths. Questions confined to omitted fallback arms no longer cost
  a reach batch; an empty question set pins no answers and preserves the setting-off statements.
  Own-first preparation, witness and reach keeping rules, answer sharing and lowering guards are unchanged.

## [0.41.2] — 2026-12-03

### Added

- **Guarded yes selection for `REBAC_CONSTANT_ARM_REACH`.** A positive fixed-target answer can select
  one unfiltered constant arrow in a granting union, retaining its live recheck. Selection preserves
  equality with current answers through guards for recursion context, shape-TRUE unions, source deadlines
  and stale inherited witness choices. Source-tagged and recursive aliases are never opened by the
  selection search. A stale yes can narrow a read after revocation or expiry, until the scope ends or a
  fresh preparation; it never widens the read. The
  own-first preparation order, statement counts, keeping rules, keys and negative lowering are unchanged.

### Removed

- Unreachable mixed own/inherited/reach batch grouping. Preparation already submits separate batches
  with distinct signatures; cross-batch answer sharing and retention are unchanged.

## [0.41.1] — 2026-12-03

### Changed

- **Decide the own constant-arm witness before reach questions.** With `REBAC_CONSTANT_ARM_REACH`
  enabled, a positive own witness now pins no reach answers and, given the same evaluator contents,
  issues exactly the same statements as with the setting off, removing the administrator's larger
  preparation statement. A reach answer remembered from an earlier read in the scope can still supply
  a current own answer: fewer statements, the same rows. Otherwise
  pending reach questions use a second batch; an equivalent current witness answer can still supply
  a reach answer. The keeping rules, guarded negative lowering and PostgreSQL planner bound are unchanged.

## [0.41.0] — 2026-12-03

### Added

- **`REBAC_CONSTANT_ARM_REACH`, experimental** (`False` by default;
  [proposal 0026](docs/proposals/0026-constant-arms-decided-in-reach.md)). Inside an evaluator scope,
  fixed-target Boolean probes let granting constant arrows answered no leave model-row permission
  statements, retaining PostgreSQL's planner bound. Correct answers on unchanged data preserve rows;
  after a change, a read can be narrower within the scope and never wider than the ordinary read.
  A yes changes no statement: yes lowering is specified and deferred. Off leaves discovery, statements
  and witness counts unchanged. The switch is released to be measured and may change or be withdrawn
  in a minor release.

## [0.40.0] — 2026-12-01

### Added

- `permission_expression` accepts an explicit `SubjectIdentity` with a native Django
  identity expression. A queryset can check a different subject for each row
  using the same lower-bound permission compiler, including nested subject sets
  and revocations in the executing statement.

## [0.39.4] — 2026-12-01

A patch release: two refusals reported as they should be.

### Fixed

- **A name that starts with a letter outside ASCII is a `ParseError`.** `parse_zed("definition éclair {}")`
  raised `AssertionError`, which a caller catching `ParseError` did not catch. Names stay ASCII.
- **`rebac check` refuses a policy the compiler refuses (`rebac.E016`).** A recursive permission with its
  recursion on the excluded side of `-`, or used twice in one expression, passed `rebac check`; `rebac sync`
  refused it only when it wrote, rolling the write back. Both now refuse it before writing, as "Effective schema
  validation failed", with the compiler's message.

## [0.39.3] — 2026-12-01

A patch release: a subject lookup builds no program for a policy already in use.

### Fixed

- **`lookup_subjects` walks a program kept with the policy.** It names its candidates by walking the policy from
  the resource (`named_subjects`), which needs to know which permissions are recursive, from the schema's
  compiled program. That program was built from the whole schema at every call. It is now built once per
  policy, from the same effective schema, and kept with it. No answer changes.

### Documentation

- **Proposal 0022, fewer statements per request** (`docs/proposals/0022-fewer-statements-per-request.md`), not
  accepted: a batched create check, the grant profile read once per scope on a denial, and batched candidate
  checks in `lookup_subjects`, with the trade-off the second one needs decided first.

## [0.39.2] — 2026-12-01

A patch release: the first read of a process, or of a new grant profile, by an actor who holds a constant arm
(an administrator) compiles much less.

### Fixed

- **A permission's constant arms are found once per policy and actor shape.** Inside an evaluator scope a read
  witnesses the constant arms of its permission (`admin->member` over a `rebac:const` relation) with one
  statement for each key it reaches and one for each of their arms. Finding a key's constant arms compiles the
  whole permission, to learn whether it holds outright for the actor's shape; the answer was kept on the
  compiler, and each of those statements made a compiler of its own. An administrator's first read in a
  process therefore compiled the whole permission once per statement, and again for every administrator whose
  grant profile differed by one kind of grant: measured on an application's people list, 20 compiles and about
  3 s for 10 statements on a loaded machine. The answer reads neither the actor's profile nor its id; it is now
  kept on the policy for each actor shape and reused by every statement, profile and actor of that shape (3.2 s
  to 0.14 s for the first administrator there, 1.1 s to 0.03 s for the next one with another profile). Where a
  caveat verdict is in reach the permission compiled reads it, and the answer is kept on the compiler, as
  before. No statement and no decision changes.

## [0.39.1] — 2026-11-30

A patch release. The denial audit records every refused write, `rebac check` refuses what `rebac sync` refuses,
the errors raised because no actor is in force share one base, five settings nothing read are removed, and a
`REBAC_*` setting the library does not know is reported. No decision changes: who is allowed and who is
denied is as in 0.39.0, and no message text changes.

### Fixed

- **The denial audit read the refused action out of the error message.** With `REBAC_AUDIT_DENIALS = True`, the
  row for a refused save or delete was built from the exception's message, split on the word " cannot ", and
  from the instance being saved. A refusal worded otherwise left no row, and any `PermissionDenied` whose
  message contained the word left one. `PermissionDenied` now carries what was refused as optional `actor`,
  `action` and `resource` attributes, given by keyword; the write gates set them, and the audit reads them and
  never the message. The exception is constructed, subclassed, copied and pickled as before.
- **The denial audit missed refused writes, named the wrong row, and wrote each row twice.** With
  `REBAC_AUDIT_DENIALS = True`: a refused queryset `update()`, `delete()`, `bulk_update()` or `bulk_create()`
  left no row; nor did a save refused for a hidden field, an expression over one, or an edge that would move,
  or a refusal inside `get_or_create()` or `update_or_create()`. A delete refused for a row it cascades to was
  recorded against the row the delete started from, and a save refused inside another write against the outer
  row. Each row was inserted inside the gate's transaction, rolled back, and inserted again. Every refused
  write now leaves one row, written once after the outermost write's transaction has rolled back, naming the
  row that was refused. A refused statement leaves one row however many rows it matched: the first refused row
  by id, or the type alone (`<type>:`) where no single row was refused. A refusal that leaves a caller's
  transaction marked for rollback is no longer replaced by `TransactionManagementError`. A write that runs on
  another thread or asyncio task than the write that started it (work a receiver hands the running context
  to) records its own refusals. If a row cannot be inserted while no refusal is leaving the write (the
  refusal was caught inside a write that then succeeded), the failure is logged on `rebac.audit` and the
  write's own outcome stands; a refused write still raises the database's error in place of the refusal, as
  in 0.39.0, and the caller's transaction stays usable. Inside a caller's transaction (an atomic block, or a
  connection with autocommit turned off) a denial row is inserted under a savepoint; in autocommit it is the
  one insert. A write that a refused write's caller runs on another thread is recorded once only when that
  thread carries the caller's context (`contextvars.copy_context().run`, or asgiref's `sync_to_async`);
  started without it, as with `pool.submit(row.save).result()` in a receiver, the refusal may be recorded
  twice, once by each write, as in 0.39.0, and both rows now name the row that was refused. Still not
  recorded: a refused save or delete of a model gated only by the library's signal receivers (the User and
  Group models, a model in `REBAC_TRACKED_MODELS`), which is raised inside Django's own save or delete where
  no audit owner is open; a refusal inside a reverse foreign-key or generic-relation manager's `set()`, or its
  `add()`, `remove()` and `clear()` with `bulk=False`, which Django runs in a block without a savepoint; and
  under `ATOMIC_REQUESTS` a row follows the request's transaction, as before.
- **`rebac check` refuses what `rebac sync` refuses before it writes.** `check` parsed and validated each
  installed app's `permissions.zed` alone, and answered `OK` for sources that `sync` and `sync --check` refuse:
  a definition or a caveat declared twice, by two apps or twice in one source, and a relation whose subject
  relation (`type#name`) names a permission, or no relation, of a type another app declares. `check`, `sync`
  and `build-zed` now read the sources through one pass. `check` fails on each of these with the line `sync`
  prints, and reports every refusal it finds where `sync` stops at the first. `sync` and `build-zed` accept and
  refuse what they did. One refusal stays with `sync`: a policy the compiler refuses (`rebac.E016`) is refused
  when the sync's transaction ends, and neither `check` nor `sync --check` reports it.

### Added

- **`rebac.NoActorError`, the base of every error raised because no actor is in force**, so that a caller
  catches one type. `MissingActorError` (a scoped read or write with no actor) and `NoActorResolvedError` (a
  value that does not resolve to a subject) derive from it. `rebac_mcp_tool` raises
  `rebac.errors.NoActorDenied` for a tool call with no actor: a `PermissionDenied` that also derives from
  `NoActorError`. Names, messages and existing `except` clauses are unchanged: a handler of `PermissionDenied`
  catches the MCP error as before, and does not catch the other two.
- **`rebac.W017`, a `REBAC_*` setting the library does not know.** A misspelled setting was ignored without a
  word and the setting it was meant for kept its default: `REBAC_SUPERUSER_BYPAS = False` left the bypass on.
  `manage.py check` now warns for every `REBAC_*` name in the project's settings that is not in the settings
  catalog, and the hint names the closest setting where one is close. A setting of the project's own under
  the prefix is reported too: give it another prefix, or silence `rebac.W017`.

### Changed

- The handlers around `Model._meta.get_field()` catch `FieldDoesNotExist` instead of `Exception`, and each
  handler that still catches `Exception` says why. Nothing changes for any field name.
- Guarded relation loading and the Strawberry-Django optimizer use one helper for the names that keep a
  resource id loaded; the optimizer's own copy is removed.

### Removed

- **Five settings nothing read.** `REBAC_RELATIONSHIP_MODEL`, `REBAC_DEFAULT_CONSISTENCY`, `REBAC_CACHE_ALIAS`,
  `REBAC_LOOKUP_CACHE_TTL` and `REBAC_GC_INTERVAL_SECONDS` had a default and a row in the settings catalog, and
  no code read them: setting one changed nothing. They are removed, and `rebac.conf.app_settings` raises
  `AttributeError` for them. `rebac.W015`, which 0.39.0 reported for a wrongly typed value of one of them, is
  retired and not reused.
- **`rebac.default_app_config`.** Django has not read it since 3.2.

### Upgrade

- **With `REBAC_AUDIT_DENIALS = True`, expect more audit rows**: one for each refused bulk write and for the
  save-path refusals listed above. A `PermissionDenied` that your own code raises from a `pre_save` receiver,
  or anywhere else outside the library's gates, is recorded only when it carries `actor`, `action` and
  `resource`; 0.39.0 recorded it when its message happened to contain " cannot ". A plain
  `PermissionDenied` that your code raises while a gate resolves an expression of yours is recorded under
  that gate's action and row; a subclass of yours raised there is left as it is, and recorded only when it
  carries the three values.
- **A CI job that runs `rebac check`** can now fail on sources `rebac sync` would have refused.
- **A project that still sets one of the five removed settings** deletes the line; nothing else changes,
  because it never had an effect. Until then `manage.py check` reports it as `rebac.W017`. Remove `rebac.W015`
  from `SILENCED_SYSTEM_CHECKS` if it is listed.
- **`rebac.W017` is a warning**: it fails only `check --fail-level WARNING`.
- Private helpers of the old audit path are gone (`rebac.mixins._maybe_audit_denial`,
  `rebac.signals.audit_backed_denials`, `rebac.signals.audit_edge_denial`); none was part of the public API.

### Documentation

- **The check table described four checks by another check's subject.** `rebac.E003` and `rebac.E004` are the
  position of `ActorMiddleware` in `MIDDLEWARE`, `rebac.E005` a malformed `REBAC_UNIVERSAL_ADMIN_ROLE`, and no
  check reports `rebac.W002`, which is now marked retired.
- **`REBAC_UNIVERSAL_ADMIN_ROLE` grants nothing by itself.** Its catalog row said its members pass every
  check. The setting names the role every role definition is expected to admit (`rebac.W004`); its members
  hold what the policy's relations and the role's membership rows give them.
- **Mechanisms that do not exist are no longer described**: `written_at_xid` is a number from the process's
  clock, not `txid_current()`; there is no `rebac.drf.spectacular` module; the three `// @rebac_…` source
  headers are optional and nothing reads them, where `docs/ZED.md` called them required; `AGENTS.md` no longer
  points at `swapper`. The `chain_resolvers` docstring said `ActorMiddleware` raises `NoActorResolvedError`;
  it installs no actor, and the first scoped read raises `MissingActorError`.
- **The `rebac.W005` row named the roadmap's proposal** beside the then-current registry recommendation. Superseded by 0.42.4: registry is deprecated; migrate to denormalized.
- **Deletes of third-party tracked models.** The writes section said they are not gated. The row's own
  delete is not; the delete is refused for what it reaches: each resource row deleted with it is checked for
  `delete`, and each row whose watched foreign key it sets to NULL is gated as a write of that column.

### Tests

- The eight tests that migrate a second database have a 60-second timeout: one of them passed the 10-second
  limit of tier 1 on a slow CI runner after the 0.39.0 merge.

## [0.39.0] — 2026-11-30

Security fixes, the settings and identity changes that were waiting for a minor, and two fixes for upgrades.
**Upgrade, and read Breaking and Upgrading first:** this release changes answers and refuses input that 0.38
accepted. The security fixes were found in 0.38.1 and in releases back to 0.1.3; there is no 0.38 release that
carries them.

### Security

These close four ways a decision was taken on something other than what it decided
about, or not taken at all: a row decided on a database other than the one it was read from or is written to,
a column value changed in place and not seen as changed, a write left ungated when the policy revision could
not be read, and permission projections that compared equal. It also fixes async sign-in with `RebacBackend`
listed. Each entry names the releases it was found in (earlier ones were not examined) and what
exposure needs. An application that uses one database is not exposed to the first two entries, with one
exception (a `refresh_from_db()` of a row built by hand, under an actor), and these fixes change no other
statement it sends. They change behaviour in the places listed under Upgrading.

- **A row is decided on the database it was read from** (0.31.0 and later). A queryset's statement is scoped
  on the database it reads. The decisions taken beside that statement were not: which `read__<field>` columns
  the reader sees on a fetched row, whether the reader holds the rows a `rebac_select_related()` joined, and
  whether a gated field may be selected as a value (`values()`, `values_list()`), filtered on or ordered by.
  All asked on the model's read alias from the router, or where the relationship model's reads are routed,
  whatever database the queryset was routed to (`.using()`, or a router that reads an instance hint).
  Exposure needs the same model read from two databases that hold different grants: a reader then saw on one
  a field they hold only on the other, and a joined row they may read only on the other; in the other
  direction a field or a joined row they hold was withheld. Each row is now decided on the alias it was read
  from (`_state.db`), the conditional-grant lookup of `REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL = False`
  included, and a queryset's field gates on the queryset's alias; a queryset nested in another runs in
  that statement, and its field gates are asked on that statement's database, each time the statement
  runs on another one.
  `refresh_from_db()` reads through Django's unscoped manager on the strength of the decision that loaded
  the row. Two refreshes have no such decision behind them: one from a database that holds other data
  (`using=`, or a `from_queryset` of the caller's, which is given no hint of the instance and with no
  router reads the default database), which showed that database's values under the first one's
  decision, and the first read of a row built by hand (`Model(pk=…).refresh_from_db()`), which no
  decision covered on any number of databases. Under an actor each is now refused unless the row is
  readable where it is read, and the fields hidden there are hidden. A database holds the row's own data
  when the router writes rows read there where it writes this one, as a primary and its replicas: a
  refresh between those is not decided again. The row asked about is the one stored under the
  instance's primary key, which is what Django reads: where rows are identified by another column
  (`Meta.rebac_id_attr`), by the identity stored there, not the one the instance holds.
- **An instance's write gates are decided on the database the write goes to** (0.24.0 and later; the save and
  delete gates since 0.1.3). A queryset `update()` or `delete()` was decided on the queryset's database. An
  instance was not: the `write` and `delete` gates of `save()` and `delete()`, the `write__<field>` gates, the
  `read__<field>` check of a write expression, the `write` check on the rows a many-to-many or backed-column
  change reaches, and the stored parents a new row is created under were all asked where the relationship
  model's reads are routed. Exposure needs two databases with different grants, as above: a writer of a row on
  one could save and delete the row of the same id on the other, where they may only read it; in the other
  direction a write they hold was refused. The gates now decide on the alias the write runs on.
  A related manager's `add()`, `remove()`, `set()` and `clear()` were preflighted on the manager's read alias,
  which takes no hint from the instance; they are preflighted on the alias Django writes the rows to.
  `save(using=)` to another database than the row's writes go to compared the row with the values loaded
  from its own, so a `write__<field>` gate was not asked for a field that differs on the second; every
  field such a save writes now counts as changed, in that save and in the saves that follow it there. So
  does every field a refresh from another database did not load. A replica's row saved to its primary is
  compared with what was loaded, as before.
- **What is asked about a row is asked on the row's database.** `instance.check_access()`, `has_access()`
  and `denied_read_fields()`, and the entry points that are handed a row (`RebacBackend.has_perm(user, perm,
  obj)`, the DRF permission's `has_object_permission`, `check_permission(action, instance)` and
  `@require_permission(resource_arg=…)`), asked where the relationship model's reads are routed. A question
  about reading the row (the model's read action, a `read__<field>` gate) is now asked on the database it
  was read from; any other, an application's own action included, on the database its writes go to, which
  is its own unless a router sends its model's writes elsewhere.
- **A value changed in place is a changed field** (0.1.3 and later). A `write__<field>` gate is asked for the
  fields a save changes, found by comparing the instance with the values it was loaded with. The comparison
  held the loaded objects themselves, so a JSON object or list changed in place (`row.data["k"] = v`,
  `row.tags.append(v)`) reported no change: the gate was not asked and the value was stored, by a writer who
  holds `write` and not `write__<field>`. Assigning a new value was refused as intended. Exposure needs a
  `write__<field>` gate on a column whose value can change in place (`JSONField`, an array or hstore column,
  a custom field with such a value). A loaded value that can change in place is now kept frozen, and a JSON
  column's value is compared as the text the column stores: `1` changed to `true` or to `1.0`, equal in
  Python, is a change. Inside the lists, tuples, sets and mappings of any other column the same three are
  told apart, a mapping's keys included. The same comparison chooses the columns written back for a row
  loaded with a hidden field, where an in-place change was silently not stored; it is stored now.
- **A write whose policy-revision read fails is not an ungated write** (0.25.3 and later). A model write asks
  once which policy is published on its database; with none (before the first `sync`, or while a migration has
  not yet created the library's tables) there is nothing to gate. Any `DatabaseError` from that read was taken
  for that state, so a cancelled statement, a statement timeout or a refused privilege left the write that
  followed without the gates on the columns the policy reads: a change to a many-to-many or foreign key that
  grants access through a relation, which no model's own `write` check covers. Now an alias has no policy only
  when its catalog shows no revision column; any other failure of the read is raised to the writer, and the
  write does not run.
- **Two permission projections are equal only when they project the same permission** (0.31.0 and later).
  `permission_expression()` kept the row's identity column in an attribute named `identity`, the name Django's
  `Expression` compares and hashes by, so every projection on a model was equal to every other, whatever its
  action and actor. A grouped query naming two of them (`.values("can_read", "can_write").annotate(...)`)
  grouped by one: on SQLite a row the actor may not read was counted under `can_read = True`; PostgreSQL
  refused the statement. The projections of one query, selected per row, were right.
- **No decision is kept inside a transaction on the database it was decided on.** Inside an evaluator scope
  a field-visibility decision and a constant-arm witness are kept for the request, outside a transaction. The
  transaction looked at was one on the databases the backend routes to, so a decision taken on another
  database inside a transaction there was kept across its rollback.
- **A question about a row is sent to its database once.** Under a router that picks a database for each
  call, a check that had compared the row's database with the routed one asked the router again and could
  be decided on another; and inside an evaluator scope a point check's answer, kept for the request, could
  be returned for a question the router had just sent elsewhere. The check is now decided on the database
  it compared, and an answer is kept under the database it was decided on.
- **Async sign-in works with `RebacBackend` listed.** The backend defined no `aauthenticate`, which Django
  6.1's `aauthenticate()` awaits on every listed backend: a failed async sign-in raised `AttributeError` when
  `ModelBackend` was listed first, and every async sign-in raised when `RebacBackend` was. It now has
  `aauthenticate` and `aget_user`, which claim no identity, as their sync forms do.

### Breaking

- **An object id of `None` is the empty id.** `ObjectRef(type, None)` and `SubjectRef(ObjectRef(type, None))` hold
  the id `""` where they held `None`, `SubjectRef.of(type, None)` gives `""` where it gave the text `"None"`, and
  `held()` and `held_many()` read a `None` candidate as `""`. Every entry answers a `None` id as it answers the
  empty id, and no statement receives `None` as an object's id. For a `None` resource id three answers change:
  - `check_access()` and `check_bulk_permissions()` of a permission that excludes a recursion, such as
    `authenticated - rec` with `rec = a + parent->rec`, while a chain of that recursion is longer than
    `REBAC_DEPTH_LIMIT`. The statement at the type tested the id for NULL where the recursion had not converged;
    bound as NULL, that test failed, the exclusion did not apply and the check answered `HAS`. It answers `NO`,
    as for the empty id. This is the one decision the fix for server-side binding (under Fixed) changes.
  - `held()` and `held_many()` on a type that stores no rows returned `None` as held when the actor held the
    action at the type, and raised `TypeError` when `None` stood beside other ids. `None` is not a candidate, as
    the empty id is not.
  - `lookup_subjects()` took the candidates of a field-backed relation from every row of its model, and returned
    those that a row-independent arm grants. It returns what it returns for the empty id.

  For an actor built with a `None` id, both forms are now the actor with the empty id:
  - `authenticated` held for both and no longer does. Wildcard grants (`auth/user:*`) hold as before.
  - `SubjectRef.of(type, None)` held the rows stored under the subject id `"None"` (which 0.37 and earlier wrote
    for it); it holds the rows stored with the empty subject id instead. A row stored under `"None"` is now named
    only by that text: `SubjectRef.of(type, "None")`.
  - `SubjectRef(ObjectRef(type, None))` held no stored row (its id was compared as NULL); it now holds the rows
    stored with the empty subject id. That is a widening: from nothing to whatever such rows grant.
  - `delete_relationship()` and `memberships.revoke()` with `SubjectRef.of(type, None)` removed the row stored
    under `"None"`, and with `SubjectRef(ObjectRef(type, None))` matched nothing; both now remove the row stored
    with the empty subject id, and leave the `"None"` row.
  - Audit rows record it with the empty subject id, where they recorded `SubjectRef.of(type, None)` under
    `"None"`.

- **A relationship write with an empty subject id is refused.** `write_relationships()` (the backend's and
  `rebac`'s) and the helpers that write through it (`memberships.grant()`, `roles.grant()`, `roles.imply()`)
  raise `ValueError: Subject IDs cannot be empty.` for a subject whose id is `""` or `None`, before anything is
  written, as they do for an empty resource id; a wildcard subject is `*`. A batch that holds one such row writes
  nothing. They stored an empty subject id, a row that every actor with the empty id holds. With `None`,
  `SubjectRef.of(type, None)` stored the row under `"None"`, and `SubjectRef(ObjectRef(type, None))` failed in the
  database: on the column's `NOT NULL` constraint in the denormalized storage, and as a `SchemaError` from
  `RebacResource` interning in the registry storage. Writing an already stored row with an empty subject id again,
  through any of these, now raises too, and so does a data migration or fixture loader that wrote one through them
  when it runs again (on a new database, say). `loaddata`, `rebac migrate-storage` and other writes to the
  relationship models store rows as written.

- **A principal whose id attribute is unset is no subject.** `to_subject_ref()` raises `NoActorResolvedError` for a
  user, a Django group, a model-owned subject (a model with `Meta.rebac_resource_type`, a user model that declares
  one included) or a `@rebac_subject` instance whose id attribute is `None` or empty, as it did for an unsaved
  user. A user, group or registered subject gave `<type>:None` or `<type>:` instead: one subject shared by every
  such principal, which held the others' grants and, under `"None"`, `authenticated`. A model-owned subject raised
  `TypeError`, which the request resolvers and `RebacBackend` did not catch, so such a user's request failed with a
  server error; it is now served as anonymous like the others. A saved user or group always has an id under the
  default `REBAC_USER_ID_ATTR = "pk"`; the users affected are those of a deployment whose `REBAC_USER_ID_ATTR`, or
  the user model's `Meta.rebac_id_attr`, names a field that can be `None` or empty. An identity attribute that
  does not exist still raises `TypeError`: that is a configuration error, not a principal without an id. Every
  surface that resolves an actor from an instance follows:
  - `with_actor()`, `as_user()`, `actor_context()`, `grant_subject_ref()`, `permission_expression(actor=...)`,
    `check_permission(actor=...)`, `memberships.grant()`, `revoke()` and `containers_of()`, `roles.grant()`,
    `revoke()` and `roles_of()`, and a create check of a relation that `proposed_relationships()` fills with such
    a principal, raise `NoActorResolvedError`. `memberships.grant(subject=Group())` stored a row under
    `auth/group:None#member`, and `memberships.revoke(subject=Group())` removed it.
  - Requests resolve such a user as anonymous: the default actor resolver (`ActorMiddleware`) returns the anonymous
    actor, and the superuser bypass does not open for such a superuser. The resolver says so once per user type and
    reason, as a warning on the `rebac` logger that names the model and the identity attribute and nothing that
    identifies the user. Without an ambient actor, DRF's permission class denies and its filter backend returns no
    rows, and the Strawberry WebSocket consumer sets no actor.
  - `RebacBackend.has_perm()` and `has_module_perms()` return `False` for such a user, unless the superuser
    bypass answers first. They answered from the shared subject's grants.
  - Deleting such a principal removes no relationship row, since it has no subject identity. Deleting one used to
    remove every row stored under the shared subject, including those the other principals held.

- **A setting's value is read by its declared type, and one it does not accept never widens what the library
  allows; `rebac.E028` stops management commands.** Every
  `REBAC_*` setting was read as written, and the boolean ones by truthiness, so a string from an environment
  variable turned protections the wrong way: `REBAC_ALLOW_SUDO = "False"` left `sudo()` allowed,
  `REBAC_SUPERUSER_BYPASS = "False"` left the superuser bypass on, `REBAC_TRUSTED_IDS = "False"` dropped the id
  guard, `REBAC_STRUCTURAL_PREFETCH = "False"` read children with no permission statement, and
  `REBAC_ENABLED = "False"` enforced while `rebac.W011` stayed silent; a falsy value of another type (`None`, `0`,
  `""`) switched off `REBAC_ENABLED`, `REBAC_STRICT_MODE`, `REBAC_REQUIRE_SUDO_REASON` and
  `REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL`; and a storage layout spelled any other way (`None` from an unset
  variable, `"Registry"`) read the denormalized table, which after `rebac migrate-storage --to registry` is the
  stale copy: grants revoked since the cutover held again, and new ones went to the dead table. Each setting now
  declares the values it accepts (ARCHITECTURE.md § Settings catalog), and a value it does not accept is read
  closed, raises where it is read, is refused by its readers, or, for a setting the library does not read, has no
  effect:
  - A boolean setting accepts `True` and `False` only, and `REBAC_ROW_SCOPE`, `REBAC_BOUNDED_WALK` and
    `REBAC_DISPLAY_FIELDS` their documented strings as well. Any other value, `"True"`, `"False"`, `1` and `0`
    included, is read as the protective reading: `REBAC_ENABLED`, `REBAC_STRICT_MODE`,
    `REBAC_REQUIRE_SUDO_REASON`, `REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL`, `REBAC_AUDIT_DENIALS` and
    `REBAC_LINT_BARE_PREFETCH` as `True`; `REBAC_ALLOW_SUDO`, `REBAC_SUPERUSER_BYPASS`, `REBAC_TRUSTED_IDS`,
    `REBAC_STRUCTURAL_PREFETCH`, `REBAC_ACTOR_PROFILES`, `REBAC_ROW_SCOPE`, `REBAC_BOUNDED_WALK` and
    `REBAC_DISPLAY_FIELDS` as `False`.
  - A number, a name, a dotted path, a subject type or a directory (`REBAC_DEPTH_LIMIT`, `REBAC_USER_ID_ATTR`,
    `REBAC_ACTOR_RESOLVER`, `REBAC_ANONYMOUS_TYPE`, `REBAC_SCHEMA_DIR` and the rest) has no reading that cannot
    widen something, and reading one of another type raises `ImproperlyConfigured` naming it. Most of these
    failed where they were used already (a string depth limit raised `TypeError`); a `bool` or a `float` for an
    int, which worked, raises too.
  - `REBAC_LOCAL_BACKEND_STORAGE` accepts exactly `"denormalized"` or `"registry"` (a `str` enum member or a
    `StrEnum` whose value is one of them included), and any other value raises `ImproperlyConfigured` at every
    query, while the server starts and logs it (`rebac.E006`). The readers tested for `"registry"` and read
    anything else as the denormalized table: right for a deployment that never migrated, the stale copy for one
    that did. So `"denormalized "` with a trailing space (from an `.env` file), a plain `Enum` member whose value
    is `"denormalized"`, and a lazy string were read as the denormalized table, and now raise at every query.
  - `REBAC_TRACKED_MODELS` accepts a list or tuple of `str` labels, and any other value stops every process:
    `django.setup()` raises `ImproperlyConfigured` naming the setting while it imports the models, so no process
    starts with the gate of a third-party backing model off. No system check runs then, and none lists it; the
    error is how an operator finds out. A one-label tuple written without its comma (`("app.Model")`) is a
    string, and the message says so; for a list or tuple it names the item that is not a `str` and its type. The
    readers took any value that was not a list or tuple as no model, and a list or tuple with an item that was
    not a `str` (`None`, a lazy translation string) as its `str` items alone: the process started, the item's
    model ungated. Both now stop the process.
  - `REBAC_BACKEND`, `REBAC_FIELD_READ_MODE` and `REBAC_ZOOKIE_TRANSPORT` reach their readers as written, as
    before, and their checks (`rebac.E001`, `E008`, `E007`) report a value they do not accept: `backend()` raises
    `ValueError` for any backend but `"local"`, every field read gate raises `ValueError` for an unknown mode, and
    an unknown transport carries no Zookie (freshness across requests only).
  - `REBAC_RELATIONSHIP_MODEL`, `REBAC_DEFAULT_CONSISTENCY`, `REBAC_CACHE_ALIAS`, `REBAC_LOOKUP_CACHE_TTL` and
    `REBAC_GC_INTERVAL_SECONDS` are not read by the library (Changed); a value of another type is reported by the
    warning `rebac.W015` and has no effect.
  - System check `rebac.E028` (an error) reports each other wrongly typed setting by name, with the value's type
    and what to write. A deployment that passes a string meaning what it says (`REBAC_ALLOW_SUDO = "True"`) got
    what it meant until now; with this release its management commands (`migrate`, `runserver`, `check`) stop on
    `rebac.E028`, and its server reads the value closed (`sudo()` refused). See Upgrading.
  - A server runs no system checks, so `AppConfig.ready()` says once per process, on the `rebac` logger, what each
    setting it does not accept is read as: an error for one that raises, a warning otherwise.
  - A system check that reads such a setting and cannot run reports that it did not run, once under each id it
    checks, at that id's level and under its own tags (`check --database default --tag database` included).
    Silencing `rebac.E028` silences none of these.

  The library does not read the strings `"true"`, `"false"`, `"1"` or `"0"` as booleans. Django's settings are
  Python values (`DEBUG = "False"` is truthy too), and a library that parsed some spellings would still have to
  refuse the next one (`"no"`, `"off"`, `"False "`); converting belongs in the settings module.

- **CI: the `postgres-delta` check is two checks** (contributors and forks; no installed package is affected).
  Tier 2 runs once per parameter binding, as `postgres-delta (client binding)` and `postgres-delta (server
  binding)`, and the nightly whole-suite job as `whole suite (PostgreSQL 16, client binding)` and `… server
  binding)`. Branch protection that requires the old name `postgres-delta` waits for a check that never reports,
  and blocks merging. This repository requires `tier 1` only, and Publish to PyPI reads `tier 1` by name.
- **A policy filter or attribute backing that names a database-generated column is refused** (`rebac.E009`).
  A `rebac:const`, `rebac:field` or `rebac:attribute` filter may not name a `GeneratedField`, on the model the
  filter applies to or on a model its lookup crosses, and a `rebac:attribute` field may not be one. Such a
  policy was accepted and broke every insert of the model, in system context too (`AttributeError`, or
  `DoesNotExist` where the key is assigned in Python): the gates on the columns a policy reads read each one
  from the instance, and a generated column's value is not known before its row is written. A write to the
  columns it is computed from was also not seen as a change to a column the policy reads. A read that reaches
  such a backing now raises `SchemaError`, as for any backing that does not resolve.

### Upgrading

- **Relationship rows and principals with an unset id.**
  - *Who is affected:* a deployment that ran 0.37 or earlier and resolved subjects from instances whose id
    attribute could be unset (a user or group id attribute other than the primary key, an unsaved group passed to
    `memberships.grant()` or `roles.grant()`, a `@rebac_subject` class whose id can be `None` or empty), built
    subjects with `SubjectRef.of(type, None)` or an empty id, wrote rows with an empty resource id before 0.23.0,
    or wrote relationship rows directly (fixtures, data migrations, the ORM).
  - *How to find out:* `python manage.py rebac unset-ids` lists every relationship row whose resource or subject
    id is `""` or `"None"`, with which id it is, and every user, group and `@rebac_subject` model row whose id
    attribute is `None`, `""` or `"None"`. It runs without the system checks, so it works while `rebac.E028` or
    another check error stops other commands. `--check` exits 1 when it lists anything, and 3 when it lists nothing
    but could not examine something (an id attribute that is a property, a setting it needs that it cannot read),
    which it names on standard error with how to examine it; without the relationship table (migrations not
    run) it says so and exits 4. It cannot run in a process that does not start (a `REBAC_TRACKED_MODELS` it
    does not accept). In the ORM:
    `active_relationship_model().objects.filter(Q(subject_id__in=["", "None"]) | Q(resource_id__in=["", "None"]))`.
  - *What to do:* a row stored under `""` or `"None"` was shared by every principal whose id was unset, and
    nothing records which one wrote it. Grant what the real principals should hold, under their own ids, then
    remove the row by its exact stored values with
    `rebac.relationships.delete_relationship(RelationshipTuple(ObjectRef(resource_type, resource_id), relation,
    SubjectRef.of(subject_type, subject_id, subject_relation), caveat_name=caveat_name))`, `""` and `"None"`
    included, or `memberships.revoke(subject=SubjectRef.of(...), container=...)` for a membership, or
    `manage.py rebac revoke <container> <type>:None[#relation]` for one stored under `"None"`. Do not delete
    them with `delete_relationships(RelationshipFilter(subject_id=""))`: an empty filter field matches every
    value. Give each listed principal an id, or keep it from acting.
  - *If nothing is done:* a row with an empty subject id grants to any actor built with a `None` or empty id,
    which `SubjectRef.of(type, None)` and `SubjectRef(ObjectRef(type, None))` now build (code that builds a subject
    from an unsaved instance's or an anonymous user's id, such as `SubjectRef.of("auth/user", user.pk)`, gets that
    actor; the second form held no stored row until now); a row stored under
    `"None"` is held by no subject the library builds, and by a principal whose id attribute is the text `"None"`
    (a username `"None"`), alone. A row with an empty or `"None"` resource id names no object. Writing a row with
    an empty subject id again refuses its batch. The principals listed cannot act.

- **Settings of the wrong type.**
  - *Who is affected:* a deployment that sets a `REBAC_*` setting to a value of another type than the one
    ARCHITECTURE.md § Settings catalog declares; most often a string read from the environment.
  - *How to find out:* `python manage.py check` lists each as `rebac.E028` (`rebac.W015` for an unread setting,
    `rebac.E006` for the storage layout), with the setting, the value's type and what to write; a process that
    runs no checks logs each once at start. A `REBAC_TRACKED_MODELS` that is not a list or tuple of `str` labels
    stops every process, `manage.py check` included, at setup with an error that names it; no check lists it.
  - *What to do:* convert in the settings module: `REBAC_ALLOW_SUDO = os.environ.get("REBAC_ALLOW_SUDO",
    "true").lower() in ("1", "true")`, `env.bool("REBAC_ALLOW_SUDO", default=True)` with django-environ,
    `int(os.environ["REBAC_DEPTH_LIMIT"])` for a number. Write the storage layout exactly `"denormalized"` or
    `"registry"`, and a one-label `REBAC_TRACKED_MODELS` tuple with its comma: `("app_label.Model",)`.
  - *If nothing is done:* management commands stop on `rebac.E028` or `rebac.E006`. A server that runs no checks
    reads each boolean closed (`sudo()` refused, the superuser bypass and the experimental mechanisms off,
    enforcement, strict mode, denial auditing and the `rebac.W003` lint on) and raises `ImproperlyConfigured`
    where it reads a wrongly typed number, name or path, logging each once at start. With a storage layout it does
    not accept, a server starts, logs an error, and raises at every query. With a `REBAC_TRACKED_MODELS` it does
    not accept, no process starts. Silencing `rebac.E028` lets commands run; it changes no reading, and a check
    that cannot run because of the setting still says so under its own ids.

- **CI on a fork.** Require `postgres-delta (client binding)` and `postgres-delta (server binding)` in branch
  protection instead of `postgres-delta`, or `tier 1` alone.
- **A filter on a generated column.** Name the columns it is computed from: where `is_published` is generated
  from `published_at IS NOT NULL`, write `{"published_at__isnull": false}`. `manage.py check` lists each one
  as `rebac.E009`.
- **Upgrading across a renamed or retired type** no longer needs `--skip-checks`. Run `migrate`, then
  `rebac sync` (with `--prune-stale` to retire what no app declares any more), then `check`. Between the two
  the checks report `rebac.W016` (below, under Changed), and `check --fail-level WARNING` fails on it until
  the sync has run.
- **An application with several databases that hold different grants** gets the decisions of the database in
  question, in both directions: what was wrongly shown or written is refused, and what was wrongly withheld or
  refused is allowed. A row is asked about reading on the database it was read from, and about anything
  else on the database its writes go to. A row read from a database that holds none of the library's
  tables cannot be asked about there: `instance.has_access()` raises that database's error, where it was
  answered from another database's grants. Ask the backend, whose question names no database:
  `backend().has_access(subject=…, action=…, resource=to_object_ref(row))`.
- **An action of the application's own** (`export`, `download`) is not a read to the library: with a
  router that sends a model's writes to another database than its rows are read from, it is asked about
  on the write database. Between a primary and its replicas the answer is the same.
- **A queryset nested in a statement on another database** (`Outer.objects.using(alias).filter(x__in=
  Inner.objects.with_actor(a))`) has its field gates asked on the statement's database. Its row scope is
  still built for the database its own router gives: inside an evaluator scope that can leave out rows the
  actor holds on the statement's database, and never shows more. Name the database on the nested queryset
  as well (`Inner.objects.using(alias)`), and it is scoped there.
- **Under a router that rotates over several replicas**, an answer kept for a request inside an evaluator
  scope is kept for each replica it was decided on: a repeated question is asked once on each replica the
  router picks in that request, where it was asked once.
- **With a primary and read replicas**, an instance's write gates, and what is asked about writing a row,
  are read on the write alias: the answers are those of the primary. What is asked about reading a row is
  read where the row was read, a replica included.
- **A `refresh_from_db()` under an actor from a database that holds other data (`using=…`, or a
  `from_queryset` that reads another database than the row's), or of a row built by hand,**
  sends one or two more statements (the row's read check, and its field visibility; one more where rows
  are identified by another column than the primary key), raises `PermissionDenied` when the actor may
  not read the row there, and hides the fields hidden there. A key no row holds is refused the same way
  for an actor who could not read such a row, where it raised `DoesNotExist`. A refresh of some fields
  also loads the row's identity. Under `sudo()`, for a row a queryset loaded and refreshed where the
  router places it, and between a primary and its replicas, a refresh reads as before. A refresh that
  names a database, or reads through a queryset of the caller's, asks the router where the row's writes
  go (`db_for_write`), with or without an actor.
- **A row saved to another database than its own** (`save(using=…)`, not a replica's row to its primary)
  is compared with nothing from then on: each later save of that instance writes every field and asks
  every `write__<field>` gate, until the row is read again.
- **A `write__<field>` gate on a column whose value changes in place** is now asked when it does. A writer
  without that gate who changed such a value in place is refused, as they were when assigning a new one.
  For a JSON column, a value equal in Python and different in the column (`1` and `true`) is a change.
- **A custom field's value with no equality of its own** (its class defines no `__eq__`) is compared by
  identity, as before: replacing it is a change, and a change made inside it is not seen. Nor is a change
  to state a value's own pickling leaves out (`__getstate__`, `__reduce__`). A value of a type of the
  application's own is compared as that type compares it. **A value that can be neither
  pickled nor copied** has nothing to compare against, and its field counts as changed at every save: its
  `write__<field>` gate, if it has one, is asked each time.
- **A write on a database whose policy revision cannot be read** raises that database error. Before, it ran
  without the gates on the policy's columns.
- **Reading a row costs a little more where it has a JSON, array or other in-place value:** the value is
  pickled once when the row loads. Measured: under half a microsecond for a small value, 5 for a 2 KB one,
  155 for a 142 KB one.

### Added

- `manage.py rebac unset-ids [--check]` lists relationship rows and principals with an unset id (Upgrading,
  ARCHITECTURE.md § Management commands). Read only.

- System check `rebac.E028`: a setting whose value has a type it does not accept (above). System check
  `rebac.W015`: the same for a setting the library does not read.

### Changed

- `rebac.E018` accepts `REBAC_TRACKED_MODELS` as a tuple of labels, as the library already read it.

- `REBAC_RELATIONSHIP_MODEL`, `REBAC_DEFAULT_CONSISTENCY`, `REBAC_CACHE_ALIAS`, `REBAC_LOOKUP_CACHE_TTL` and
  `REBAC_GC_INTERVAL_SECONDS` are documented as what they are: reserved, not read by the library, and without
  effect. The settings catalog described a swappable relationship model, a default consistency, an `accessible()`
  cache with a TTL and an expiration task that the library does not have. They stay accepted in this release.
- **A stored policy behind the installed code is a warning, not a stop** (`rebac.W016`). The checks on
  relation backings (`rebac.E009`) and on a model's subject relation (`rebac.E011`) compare the policy stored
  in the database with the installed models. After an upgrade that renames or retires a type, or moves a
  column a relation is backed by, the two do not fit until `rebac sync` runs, and the failed check stopped
  `makemigrations` and `migrate`, which have to run first. A backed relation a sync wrote and nobody has
  edited since, which the installed apps no longer declare as it is stored, is now reported once as
  `rebac.W016`, and what the apps declare in its place is checked instead; so is a subject relation the
  apps declare and the stored policy does not hold yet. A relation an administrator edited or created
  (one deleted and written again by hand included), one stored as the apps declare it, and a
  policy set with `set_schema()` are checked as before. Evaluation does not change: the stored policy is in
  force until the sync, and a read that reaches such a relation raises `SchemaError`.

### Fixed

- **Statements are valid under psycopg's server-side binding and prepared statements.** With Django's
  PostgreSQL option `server_side_binding: True`, parameters reach PostgreSQL apart from the statement, and it
  must type each one from its context; `prepare_threshold` does not matter. A point check (a create-rule check,
  `check_access`, `held`, `held_many`) whose permission reached a stored relation's closure, an attribute
  relation or a recursion tested its resource id parameter as `%s IS NOT NULL`, which gives the parameter no
  type, and failed with `could not determine data type of parameter $n`. That parameter is bound to the
  resource's id, which is never `None` (under Breaking), so the test is now decided while compiling and not sent:
  under either binding, and on every database, those statements lose `%s IS NOT NULL` and one parameter. Rows and
  statement counts do not change, nor do decisions, except one for a `None` resource id (under Breaking, the first
  entry). No other statement the
  library sends depends on the binding: none sets a parameter in `SET` or DDL, and none sends two commands at
  once.

- Tier 2 and the nightly whole-suite PostgreSQL job run under both bindings (`REBAC_TEST_POSTGRES_BINDING=server`,
  read by `tests/settings_postgres.py`), and the tests that failed only under server-side binding, slow ones
  included, are marked `pg_delta`. Tier 1 fails a test during which a statement tests a parameter for NULL
  (`tests/conftest.py`, the forms it reads in `tests/test_untyped_parameter_check.py`): that one shape is caught on
  SQLite, in every test, and the tier 2 run under server-side binding is the guard for every other.

### Documentation

- `README.md` and ARCHITECTURE.md § Testing say what is supported on PostgreSQL (server-side binding, prepared
  statements at any `prepare_threshold`) and what is Django's own limit: at threshold 0 PostgreSQL refuses to
  prepare the schema editor's two-command statements, such as adding a foreign-key column to an existing table,
  so such a migration fails; from threshold 1 psycopg prepares a statement only from its second execution. They
  also say what the run under server-side binding tests: statements are valid and return the same rows and
  decisions. Plans are tested under the default binding only: `make test-pg-scale` runs under it whatever
  `REBAC_TEST_POSTGRES_BINDING` says, since its frozen plan fingerprints are that binding's, and no test covers
  the generic plans PostgreSQL may give a prepared statement after its fifth execution.
- **What a write gate locks.** `docs/ARCHITECTURE.md` said a gate locks the rows it decides on. Only the gate
  on a column the policy reads does. A write that changes no such column (`save(update_fields=…)`, a save of
  a row loaded with a hidden field, a queryset `update()`, `bulk_update()`, a delete) takes no lock, and can
  run after another connection has committed a change to what its check read. The document now says so, and
  that a rule which must hold against concurrent writers ("a published row never changes") needs the model's
  own lock or a database constraint.
- **Why a PostgreSQL test read can run for minutes.** `CONTRIBUTING.md` and the `Makefile` blamed "fresh,
  unanalyzed tables under load". The cause is autovacuum: due on a table after an earlier test's rolled-back
  rows, it visits it during a later test and records it as empty, and PostgreSQL then plans every read of it
  as if it were. The suite now switches autovacuum off for the tables of its PostgreSQL test databases
  (`tests/conftest.py`); an application's own test suite is exposed the same way.

## [0.38.1] — 2026-11-25

Partial support for SQLite 3.54, which uv's CPython 3.14.10 bundles. SQLite 3.54 refuses the statements a wide
policy compiles to; this release writes them in a form it accepts where one exists. It is not full support: a
statement that holds a recursive closure (a group whose members are groups, a folder under a folder) and
unfolds past 1,000 cursors, and a statement past 8,000 cursors, are refused as before, and an application whose
policy produces them still needs SQLite 3.53 (CPython 3.14.9) or PostgreSQL for those reads. Measured on one
application's test suite on SQLite 3.54.1: 891 tests did not pass with 0.38.0, 308 do not with this release.
Nothing changes on PostgreSQL, on SQLite before 3.54, or for a statement under 900 cursors: the statements the
policy benchmark sends on PostgreSQL are byte for byte those of 0.38.0.

### Fixed

- **A wide policy is read on SQLite 3.54 and later, where SQLite accepts a form of its statement.** SQLite 3.54
  refuses a statement (`VIEWs and/or subqueries nested too deep`) when the cursors it has allocated reach
  `SQLITE_LIMIT_EXPR_DEPTH` as it resolves a reference to a common table expression, and it counts a copy of a
  common table expression at every reference to it. The limit is 1,000 on a standard build. The library writes a permission's id sets as common table expressions, and
  a wide policy's reads unfold to more: on SQLite 3.54.1, nine tests of tier 1 failed and `make bench-smoke` was
  refused 50 of its 88 reads. uv's CPython 3.14.10 bundles SQLite 3.54.1.
  On SQLite 3.54 and later, a statement that would unfold to 900 cursors or more now has each id set written
  where it is named, as a subquery in the FROM clause, and names no common table expression of the library's.
  Its values are bound in the order of its text, a set's values at each place it is written. A second binding
  of the same sets in one statement (another actor's scope) is written in place at any size. Every other
  statement under that count, every statement on an older SQLite and every statement on PostgreSQL keep their
  text.
  Measured on SQLite 3.54.1: `make bench-smoke` returns the rows of all 88 reads in the statement counts of
  SQLite 3.53.1, and tier 1 passes. 51 of the 88 reads send a statement written in place: their SQL is 3.5
  times as long at the median and 5.1 times at most (the widest read sends 1.59 MB where it sent 460 KB). With
  both forms run on SQLite 3.53.1, those reads take about twice as long at the median and up to 3.4 times,
  the widest 74 ms where it took 27, at the benchmark's smallest size; the benchmark's process peaks at 430 MB
  where it peaked at 310 MB. A bulk check sends one statement for each item whose statement is written in
  place (60 statements where it sent 30, for 60 wide items).
  Some statements are still refused on SQLite 3.54 and later, and read by an older SQLite and by PostgreSQL.
  The one that matters most: a statement that holds a recursive closure (a group whose members are groups, a
  folder under a folder) which SQLite resolves after the statement has allocated 1,000 cursors, because a
  recursive common table expression keeps its name. A wide policy with such a relation is refused as before,
  and so is a bulk check that gathers into one statement enough items that each hold one.
  The others: a statement past 8,000 cursors or 2,000,000 characters in place, as a policy whose paths double
  at each level, or a wide policy read for three or four actors in one statement; one that also names a common table expression of the application's which SQLite resolves
  after 1,000 cursors; several scopes embedded in a root that does not share id sets (a plain Django root
  without `share_id_sets()`, a write), each counted alone; and one that reads a model backed by a database view
  at many places. See Known limits in `docs/ARCHITECTURE.md`.

### Changed

- **CI runs tier 1 on two SQLite versions.** The `tier 1` and `postgres-delta` jobs, the release workflow and
  `.python-version` stay on CPython 3.14.9, whose SQLite is 3.53.1: they read the statements SQLite 3.54 still
  refuses. A new job, `tier 1, SQLite 3.54`, runs `make check` on CPython 3.14.10, where the tests of those
  reads state the refusal instead. No installed package changes.
- **One slow test has a time limit of its own** (`test_thirty_three_thousand_arrow_readers_see_a_new_grant`, 900
  seconds). It writes 33,000 relationships one at a time inside one transaction, and PostgreSQL, whose
  statistics still call the table empty, picks the index for each row's lookup arbitrarily: about 170 seconds on
  a CI runner with one index, about 300 with another, on 0.37.0 as on 0.38.0. The whole-suite job's limit of 300
  seconds was met by the slower plan, not by a change in the library.

## [0.38.0] — 2026-11-24

A security release: upgrade. It fixes ways a queryset could read with a permission scope other than the one in
force, or with none: one queryset object evaluated under two decisions, or again after its scope raised; a
queryset embedded in another statement, built under one actor and read under another (the rows it selects, its
field-read check, and the rows a write selects by it); a prefetched related manager streamed with `iterator()`;
and rows held, or read again, without their redaction and guards. Each entry under Fixed names the releases it
reaches and what exposure needs. It also fixes the grant profile's read past its bound and six defects of the
experimental structural prefetch, one of them shared with the bounded walk. The fixes change behaviour in seven
places, listed under Upgrade; one reverses what 0.31.5 specified for a queryset embedded inside a `sudo()` block,
which is why this is a minor version. The statements the policy benchmark sends (414, over a real policy) are
byte for byte those of 0.37.0.

### Fixed

- **An actor's grant profile is read past its bound under a policy with no stored relation** (0.35.2 and later).
  When more than 1,000 relationship rows name an actor (left by an earlier policy, or of relations no longer
  declared) and no relation of the policy can hold stored rows (every one is field- or constant-backed), a read
  inside an evaluator scope raised `ValueError: zip() argument 2 is longer than argument 1`: the statement that
  probes each stored relation name had no name to probe and selected the whole generation row. There is nothing
  to probe then, and the profile is the keys the first statement read; no second statement is sent.
- **Structural prefetch no longer delivers a child past the depth limit** (0.36.0 and later,
  `REBAC_STRUCTURAL_PREFETCH`). A recursion is read to `REBAC_DEPTH_LIMIT` hops from where its component is entered.
  A child whose permission, or a permission its union opens on the way to the arm, is in the recursive component
  of the arm's target (the subfolders of a folder whose `read` is `parent->read + viewer`, or two types whose
  permissions recurse through the delivered key) reads the parent's permission one hop into that component, with
  one hop less of the limit than the parent was admitted with. The children of a parent admitted at the limit were
  delivered though the scoped read withheld them. Such an edge now keeps the children's statement. An arrow into a
  recursion from another type (a document's `folder->read`) enters it afresh and is delivered as before.
- **Structural prefetch delivers children only on the database their parents were read from** (0.36.0 and later).
  The record of admission kept primary keys alone, so parents read from one database delivered the children of a
  prefetch read from another, where the children's own statement admitted none. Admissions are kept per database.
- **A permission declared under a built-in name is not a union arm** (structural prefetch and the bounded walk,
  0.36.0 and later). Inside an expression `authenticated` and `anonymous` are the actor's state, whatever the
  definition declares under those names, but both mechanisms opened a permission declared as `anonymous` (or
  `authenticated`) into its expression: structural prefetch delivered children through an arm the compiled
  statement does not read, and the walk in `"prove"` mode held ids it denies. Both now resolve names through the
  functions the compiler uses, `rebac.schema.ast.is_builtin_reference` and `member`, and so does the reachability
  the compiler's program and its caveat verdicts follow, which still counted the declared permission's relations.
  For a policy that declares a permission under a built-in name and names the built-in in another permission's
  expression, the statements of reads that reach the built-in change, and no answer does: the compiled expression
  read the built-in there, never the declared permission. They no longer read the caveat verdicts of a relation
  reached only through the declared permission (one statement fewer per such read), so the caveat keys those
  verdicts named leave the scope, point-check and `held_many` statements, and a point check that took a lower and
  an upper bound takes one statement; nor do they decide an inherited constant-arm witness reached only through it
  (one statement fewer), so the scope selects that parent's ids as an id set of its own. No statement is added.
  Measured on four such policies in both storage layouts: 7,190 operations, the same answers, 13,176 statements
  where there were 15,572. Three policies that declare no permission under a built-in name (one names both
  built-ins) compile the same statements.
- **Structural prefetch delivers nothing while any override is stored, as specified** (0.36.0 and later). It looked
  only for the arms and sites that permission overrides tag, so a recaveat override, which tags none, left
  deliveries on.
- **A queryset whose scope raised read unscoped rows when it was evaluated again.** Every published release
  (0.1.4 and later; 0.1.3, where the code first appears, was tagged and not published, and the package index lists
  no older release). A queryset recorded its permission scope as applied before building it. When building it
  raised, the exception reached the caller, but the same queryset object, evaluated again, ran its own conditions
  with no permission condition: every row they select, whoever the actor. Building the scope reads the policy
  (under a stored policy, its published revision and rows), compiles it, and inside an evaluator scope reads the
  actor's grant profile, so what raised there includes a `SchemaError` (a policy the compiler refuses,
  `rebac.E016`, or a stored policy that no longer loads), a database error in one of those statements (a cancelled
  or timed-out statement, a lost connection), the profile's `ValueError` of 0.35.2 to 0.37.0 (above), and any other
  exception or an interrupt. The paths that reuse the object: iteration and `list()`, `len()`, `bool()`, `count()`,
  `exists()`, and `async for`, `acount()` and `aexists()`, which run them (0.1.4); `iterator()` (0.7.0);
  `aggregate()`, `aiterator()` and `aaggregate()` (0.11.1). The same object embedded in another statement as
  `Subquery(qs)`, `Exists(qs)` or a lookup on its query (`filter(x__in=qs.query)`) carried the record and ran
  unscoped too (0.22.0 and later, since embedded querysets are scoped), and so did `copy.deepcopy(qs)`. Another
  thread evaluating the same object while the scope was built found it recorded and read every row. A set
  combination ran with its operands scoped before the failure and the others unscoped, and with
  `REBAC_STRUCTURAL_PREFETCH` (0.36.0 and later) the unscoped rows admitted their children, delivered with no
  permission statement. Field read gates still applied to the rows. Exposure needed code that catches the
  exception and evaluates the same object again: Django's views, templates, paginator (which counts the queryset,
  then slices a clone), DRF and `get_object_or_404` clone the queryset or let the exception end the request,
  where a retry wrapper around a function given the queryset, an exception handler that renders it, or an
  interactive shell reuses it. A refused policy and the profile's `ValueError` raise at every first evaluation, so
  such code met them every time; a cancelled statement, when it struck. Not affected: a clone (`filter()`,
  `all()`, `get()`, `first()`, `values()`, `in_bulk()`, slicing, a lookup on the queryset itself such as
  `filter(x__in=qs)`, a prefetch's queryset), which builds its own scope; writes (`update()`, `delete()`,
  `bulk_update()`), which select their rows by a scope of their own; `MissingActorError`, raised before a scope is
  recorded, and the field guards' `PermissionDenied`, raised after it is built. The scope is now built on a copy of
  the query, which replaces the queryset's own once complete and is recorded only then: a queryset whose scope
  raised keeps no part of it, and its next evaluation, embedding or copy builds the scope again, so it raises
  again or reads what the scope admits. Two threads evaluating one object each run the scope they decided.
- **A queryset's scope is decided where it is evaluated, at every evaluation.** Every published release (0.1.4 and
  later). A queryset kept the scope its first evaluation built and never compared it with the context of a later
  one. An evaluation that leaves no result cache (`count()`, `exists()`, `aggregate()`, `iterator()` and the async
  forms), and a list, `len()` or `bool()` after one of them, read with the first evaluation's scope: after a count
  inside a `sudo()` or `system_context()` block, every row; after one actor's count or existence test, that
  actor's rows, for the next; after a count with `REBAC_ENABLED = False`, every row once it is `True`. `iterator()`
  and `aiterator()` read with the scope of the evaluation that filled the result cache. The paths: iteration,
  `len()`, `bool()`, `count()`, `exists()`, `async for`, `acount()` and `aexists()` (0.1.4), `iterator()` (0.7.0),
  `aggregate()`, `aiterator()` and `aaggregate()` (0.11.1). Exposure needs one queryset object evaluated under two
  decisions: a total counted, or an existence tested, inside a bypass block and the same object read after it; or
  one object kept across requests or tasks (a module or class attribute evaluated directly, where Django's generic
  views and DRF evaluate `.all()` of it), so that one actor's count decides the next actor's read. A pinned actor or
  bypass (`with_actor()`, the queryset's own `sudo()`) was never affected: it wins over the context at every
  evaluation, as before. Each evaluation now decides again, by the same function (`effective_actor()`) with the
  database it reads, and builds the scope again where the decision differs, at the cost of building a clone's
  scope; the same decision costs one comparison and no statement. A queryset routed to another database between
  two evaluations is built for that database, where it ran the first database's statement before. Unchanged: a
  scope keeps what it pinned when it was built (its policy; its caveat verdicts, taken from the stored caveat
  payloads under that policy revision, with no request context; inside an evaluator scope, the constant-arm
  witnesses decided then) when it is read again in another evaluator scope; rows a queryset holds are
  handed out as Django hands them out, whatever the context; an eager `scoped()` queryset keeps the actor it
  pinned; a scope built before a policy revision was published stays closed by its revision fence until it is
  built again.
- **An embedded queryset is decided where it is embedded** (0.22.0 and later, since embedded querysets are scoped;
  verified on 0.34.0 and 0.37.0).
  The same object embedded in another statement as `Subquery(qs)`, `Exists(qs)` or a lookup on its query
  (`filter(x__in=qs.query)`), or deep-copied and then embedded, kept the decision of its last evaluation, where
  every direct read, and a lookup on the queryset itself (`filter(x__in=qs)`), decided again: one object embedded
  two ways gave two answers. After the member's `count()`, the outsider's `filter(thread__in=Subquery(ids))` read
  the member's threads; after an administrator's `iterator()`, `Exists(threads)` was true for everyone; in strict
  mode, after the actor's context had closed, the embedding read with that actor's scope where reading the
  queryset raised `MissingActorError`. Exposure needs one queryset object read under one actor and embedded under
  another or with none, the shared-object case above. The queryset's query also kept its decision in a record
  beside it, published after it: another thread evaluating the same object in between could leave one
  evaluation's query under another's record, and an embedding read the record. Embedding now decides by the same
  rule as an evaluation, from the decision the query itself carries, published with it at once. An eager
  `scoped()` queryset keeps the actor it pinned wherever it is embedded.

  The scope an embedded queryset was given where the enclosing queryset was built also stayed with the enclosing
  queryset and its clones, whether the enclosing queryset's own decision changed with the actor or not (it pinned
  its own `sudo()` or `with_actor()`), in every position of the statement but `order_by()`: a `filter()` or
  `exclude()` condition, an annotation (`annotate(v=Subquery(...))`), an `alias()` and a filter on it, an
  aggregate's `filter=`, a `Case`/`When` condition, a `Window`, a `FilteredRelation` condition, an operand of a set
  combination, `values()` over an annotation, and the right of an `In` lookup (`filter(x__in=Subquery(qs))`,
  `filter(x__in=qs)`); 0.22.0 and later (verified on 0.34.0 and 0.37.0). Built under the member and read under the
  outsider, they read with the member's scope. The kept decision also carried the member's field-read check
  (`REBAC_FIELD_READ_MODE`), 0.27.0 and later (the release that first checked an embedded queryset's fields;
  verified on 0.34.0 and 0.37.0): a condition on a gated field,
  `Message.objects.sudo(...).filter(Exists(Thread.objects.filter(pk=OuterRef("thread"), label="second")))`, built
  under the member, who may read `label`, and read under the outsider, who may not, was not refused: it answered
  the outsider `[2]` and a count of 1 (and so did `exists()`, `aggregate()`, `iterator()`, `values_list()`,
  `explain()`, `str(query)` and a distinct count), and the outsider learned which thread is labelled "second".
  Writes were selected by the kept decision too: an `update()`, `delete()` or `bulk_update()` whose conditions
  embed such a queryset (directly, or through a filter on an annotation), built under the member and run under the
  outsider, wrote or deleted the rows the member's scope selected (thread 2 above). The writer's own write or
  delete permission still applied, but which rows were written depended on data only the member could read. A
  class-level queryset built at import with nothing in force
  (`queryset = Thread.objects.annotate(v=Subquery(...))`) raised `MissingActorError` there in strict mode, and
  does still; without strict mode its embedded queryset was decided as "no actor, every row" and stayed so for
  every reader. Exposure needs an enclosing queryset built under one actor and read, or cloned and read, under
  another: one kept across requests or across the actors of one process (cached on a module or a class after it
  was built under an actor), or, without strict mode, the class-level queryset above. An embedded queryset that
  pins nothing of its own (no `scoped()`, `with_actor()` or `sudo()` on it) is now decided by each statement that
  compiles it, in every position: compiled as it is for the same decision, and resolved again into the statement
  for another, as
  Django resolves a condition again when it compiles, from conditions of its own, so that compiling leaves the
  statement it is embedded in as it was. The field-read check of what it filters, orders or selects on is made
  again for each other decision, with the actor decided then, and is not made for a bypass: the outsider's
  statement above is refused, as the one built under the outsider is, and the writes above select by the writer's
  scope. `iterator()` and `aiterator()` decide everything up to their first rows (the scope, the guards, the
  embedded querysets, the statement) in the context they were called in, without an evaluator scope that has
  closed since, and keep that context no longer. A queryset built inside a `sudo()` block and embedded there pins
  nothing, so outside the block it is decided for the actor in force; with `scoped()` inside the block, or its own
  `sudo()`, it keeps the bypass, and each statement that runs it outside a block audits it, as before.
- **A queryset holds rows only once they are safe to hand out.** The result cache was filled before the
  prefetches, field redaction and the `rebac_select_related()` guards ran on it. When one of them raised (a
  related row the guard refuses, a prefetch or redaction statement that fails or is cancelled), the exception
  reached the caller and the queryset kept the rows: iteration, `len()` and `bool()` ran the work again, but
  indexing, slicing, `first()` and `last()` of an ordered queryset, `repr()`, `count()`, `exists()` and a
  paginator's page read them as they stood, with unredacted gated fields (0.7.0 and later) and a related row the
  guard had refused (0.8.0 and later). And from 0.23.0 the record that the held rows had been redacted outlived
  them: after `update()` or `delete()` (which drop the rows held, as Django's do) or `copy.deepcopy()` (which
  copies none), the next evaluation read rows again and neither redacted nor guarded them, with no failure
  needed. Exposure: the first needs code that catches the exception and goes on with the same queryset, or an
  error report that prints the failing frame's local variables (Django's technical 500 page under `DEBUG`, and the
  HTML report `AdminEmailHandler(include_html=True)` attaches, show each with `repr()`, so a held row shows what
  its `__str__` shows); the second, a queryset read again after a queryset `update()` or `delete()` through it, or
  a deep copy of an evaluated queryset. Rows are now read, stamped, prefetched, redacted and guarded aside, and
  become the cache only once all of it has succeeded; rows read again are redacted and guarded as the first were.
  Rows Django's prefetch hands a related manager, finished by the read that loaded them, are dropped when their
  redaction for the manager's actor raises. Unchanged: `iterator()` and `aiterator()` already yielded a chunk
  only once it was finished.

- **A related manager filled by a prefetch scopes what `iterator()` reads.** `iterator()` (0.7.0 and later) and
  `aiterator()` (0.11.1 and later) applied the scope only when the queryset held no rows. A related manager
  Django's prefetch fills (a reverse foreign key, a many-to-many relation from either side) holds the rows the
  prefetch read for it, scoped, and a query of its own that nothing scoped; Django's `iterator()` runs that query
  whatever is held. So `thread.messages.all().iterator()` after `prefetch_related("messages")` or
  `rebac_prefetch_related("messages")` returned every message of the thread, with no permission statement.
  `aggregate()`, a clone (`filter()`, `values()`, slicing) and an embedding were scoped: they never read the cache
  to decide. Exposure: code that streams a prefetched to-many relation with `iterator()` or `aiterator()` (an
  export, a streaming response over a row's children). Whether a scope is applied is now read from the query
  alone, so every statement is decided where it runs. The manager decides as a related manager's read does: by
  the actor it took from its row when the prefetch built it, else the ambient actor or `sudo()` block, and with
  neither raises `MissingActorError` in strict mode. Unchanged: the rows it holds are handed out as held rows are,
  and `count()` and `exists()` answer from them.
- **A structural delivery lasts the one evaluation it was decided for** (`REBAC_STRUCTURAL_PREFETCH`, experimental
  and off by default; 0.36.0 and later). A child query bound to parents the running prefetch had admitted carried
  no permission statement wherever its scope was applied inside the prefetch (a list, a count, an existence test,
  an aggregate, `iterator()`, an eager `scoped()`), and the queryset kept that decision. So `iterator()`,
  `aggregate()` or an embedding of the same queryset after its delivered evaluation, a count or `scoped()`
  queryset decided inside the prefetch and read after it, and the same queryset evaluated again after its
  delivered evaluation raised, read the parents' children with no permission statement, though the actor may have
  lost the parent since. Exposure needs a queryset evaluated or scoped while a prefetch delivers children and kept
  beyond it; the querysets Django's prefetch builds are its own, so it needs code that runs inside the prefetch
  and keeps what it evaluated. Only the evaluation that reads the child rows inside the running prefetch is
  delivered now, and the queryset keeps no delivered query: whatever it sends next is decided again. What a
  prefetch delivers is unchanged.
- **The record of a structural delivery serves only the prefetch running it, where it runs**
  (`REBAC_STRUCTURAL_PREFETCH`, experimental and off by default; 0.36.0 and later). The parents a running prefetch
  admitted were recorded in a context variable, with no end and no owner, so a context copied while the prefetch
  ran kept the record: code run in that context afterwards, or meanwhile in another thread or asyncio task, had a
  child queryset bound to those parents delivered with no permission statement, though the actor may have lost
  them, and admitted its rows in turn (a part delivered under a message delivered that way). Carriers of a copied
  context: a signal receiver that calls `contextvars.copy_context()` (to hand work to a pool, say), an asyncio task
  created during the evaluation, a thread that inherits its creator's context (the default on a free-threaded
  build). The record now serves only the thread, and the asyncio task in it, that opened it, and is closed when
  the prefetch that opened it ends: anywhere else, and after, nothing is delivered or admitted, and the read keeps
  its statement. An evaluation through Django's async ORM (`async for`, `sync_to_async`) still delivers: the whole
  evaluation runs in one worker thread.

### Upgrade

- **Embedding a queryset with nothing in force raises in strict mode.** A queryset that pins nothing of its own,
  embedded anywhere in a statement (`Subquery()`, `Exists()`, an annotation, a lookup on it or its query), raises
  `MissingActorError` when that statement is compiled with no actor and no `sudo()` block in force, as reading it
  does: a queryset evaluated inside `actor_context()` and embedded after the context closed, and an enclosing
  queryset built under an actor (its own `sudo()`, say) and read after it, printed (`str(qs.query)`) or explained
  (`explain()`). It read, printed and explained with the closed context's scope before. Pin the actor with
  `with_actor()`, or make the embedded queryset eager with `scoped()` inside the context. `iterator()` and
  `aiterator()` compile when their first rows are read, in
  the context they were called in: a `PermissionDenied` of the field-read check on an embedded queryset decided
  again there is raised by that first read rather than by the call.
- **A queryset embedded inside a `sudo()` block no longer carries the block's bypass outside it.** Embedded in an
  annotation or as a lookup's value inside the block and run after it, it is decided for the actor in force there
  (without strict mode and with no actor, every row, with no audit row, as any read with no actor); it read every
  row before, audited as a bypass. Make it eager with `scoped()` inside the block, or give it its own
  `sudo(reason=...)`, to keep the bypass outside the block.
- **A prefetched related manager's `iterator()`, `aiterator()` and `aggregate()` need an actor.** They are scoped
  now (above): with no actor taken from the row and none in force, strict mode raises `MissingActorError`, as
  iterating the manager already did. They read every row of the relation before.
- **Non-strict deployments (`REBAC_STRICT_MODE = False`) can read more rows from a reused queryset.** A queryset
  evaluated under an actor and read again, or embedded, with no actor in force now reads what non-strict mode
  specifies for no actor, every row its conditions select; it read with the earlier actor's scope before. Only a
  queryset object reused across contexts is concerned: clone it per context, or pin its actor.
- **Non-strict deployments: a class-level queryset with an embedded queryset reads per reader.** Built at import
  with nothing in force (`queryset = Thread.objects.annotate(v=Subquery(Message.objects.filter(...)))`), its
  embedded queryset was decided as "no actor, every row" and every reader got the unscoped value. Each reader's
  statement now decides it for that reader: an actor reads the values it may read, and a read with no actor reads
  every row, as before.
- **A read router is asked once for an evaluation, and once for each queryset embedded in its statement**, where
  it was asked three or four times for the evaluation and once or twice for each embedded queryset: the
  evaluation's call comes after the bypass audit row is written, as before, and its statement runs on the
  database the scope was built for; an embedded queryset's call comes where the statement compiles, and once more
  where the embedded queryset is built, as before. A router whose answer changes between calls no longer splits one
  evaluation between databases; one that alternates between evaluations makes each switch build the scope again,
  and inside an evaluator scope that build reads the other database's grant profile, one statement more per
  switch.
- **The bypass audit rows of an `iterator()` or `aiterator()` read carry the actor of the context it was called
  in**, when its rows are consumed in another: the rows of a `scoped()` or `sudo()` queryset embedded in it (both
  methods), and `aiterator()`'s own. They carried the consumer's actor before (`iterator()` wrote its own at the
  call already). `aiterator()` now writes its own row from the worker thread, where the mark of an entry audited
  for the actor and evaluator scope is kept, so `aiterator()`, `acount()` and `aiterator()` again under one actor
  and evaluator scope write one row, where 0.37.0 wrote two.

## [0.37.0] — 2026-11-19

PostgreSQL statements change for an actor whose profile folds more than one constant arm of a permission: they
are shorter. Rows, decisions and statement counts do not change, and no other database is affected.

### Changed

- **Folded constant arms leave one planner's bound, not one each** (proposal 0019, PostgreSQL). Where an actor's
  profile folds a constant arm, its place keeps `(SELECT FALSE)` so that PostgreSQL still plans the id set as
  large as its table. Each folded arm kept its own, and a bound was not treated as false: a union of them became
  an id set, a permission made of them a common table expression, and an exclusion on them was compiled. A policy
  that grants roles on every row through constant relations (`reads->member`, united through named permissions,
  less an exclusion) paid for each in every statement of an actor that held none. A union of bounds is now one
  bound, a bound beside a condition or less an exclusion is that bound, a permission that compiles to bounds
  alone builds nothing, and an arrow into such a permission is a bound of its own type. Statements of actors with
  several folded constant arms are shorter; rows and decisions do not change, and every id set that had a bound
  keeps one.

## [0.36.1] — 2026-11-19

### Fixed

- **`rebac.managers` imports before the app registry is populated again.** In 0.36.0 it imported two of the new
  modules (`rebac.rowscope`, `rebac.walk`), which imported the relationship model as they loaded, so
  `from rebac.managers import RebacQuerySet` raised `ImproperlyConfigured` in a module imported before
  `django.setup()`: an application's own base classes, or a pytest plugin. 0.35.2 and earlier allowed it. The two
  modules now read the model when a walk runs. Nothing else changes; statements and decisions are those of 0.36.0.
- A test imports every module of the package with no settings configured, except a named list of the ones that
  define models or read settings as they load, so a module on an application's import path cannot start needing
  the registry unnoticed.

## [0.36.0] — 2026-11-19

Nothing changes for a deployment that sets none of the settings below: statements, statement counts and
decisions are those of 0.35.2.

### Added

- **`REBAC_ENABLED`** (`True` by default). `False` enforces nothing: every
  caller, with an actor or without, reads and writes every row; no scope, guard or
  field gate is applied and no permission statement is issued. For a deployment with
  one trusted user, and for measuring an application's own queries. Relationships and
  the policy are still stored, so removing the setting restores enforcement on the same
  database. The library reports the state with system check `rebac.W011` and one
  warning on the `rebac` logger at startup. See `docs/ARCHITECTURE.md § Unenforced
  deployments` and proposal 0021.
- **Switchable read mechanisms, experimental** ([proposal 0020](docs/proposals/0020-switchable-read-mechanisms.md)),
  each a setting that is off by default and changes no statement while it is off. They are released to be
  measured, and may change or be withdrawn in a minor release:
  - `REBAC_STRUCTURAL_PREFETCH`: children of parents a prefetch just admitted are read by foreign key where the
    policy proves the parent's action grants theirs.
  - `REBAC_ROW_SCOPE`: the scope of a statement a queryset runs itself is written as conditions on each row
    instead of membership in the ids the actor holds. PostgreSQL's JIT must be off for it.
  - `REBAC_BOUNDED_WALK`: `held` and `held_many` are answered by lookups on the rows the ids name; `"decide"`
    reads the whole permission and answers no as well.
  - `REBAC_DISPLAY_FIELDS` with `Meta.rebac_display_fields` or `rebac.display.declare`: what a related row
    shows to a reader of the row that refers to it.
  - `REBAC_TRUSTED_IDS`: a stored id of an integer identity is converted by the cast alone.
  - `rebac.snapshot.read_snapshot()`: one transaction for a unit of reading in which decisions are kept.
  - `rebac.testing.compare_mechanisms` and `format_mechanisms` run one read under combinations of settings and
    report statements, SQL size, time and whether the result changed. `rebac.rowscope.explain` says whether a
    permission is written as row conditions and what stops it.

  A compiled answer is one statement and reads one state of the data. `REBAC_STRUCTURAL_PREFETCH` and
  `REBAC_BOUNDED_WALK` read several statements, each seeing the state committed when it runs: they are exact
  inside one snapshot (a transaction on a connection configured for repeatable read) and can assemble a decision
  from adjacent states otherwise. The proposal's known limits list this and the rest.
- **`rebac.skeleton.export(directory)`** writes a project's effective policy (`policy.zed`) and, for each model
  the policy touches, only what the policy reads of it (`skeleton.json`). No row is read.
- **A policy benchmark** in the repository's `tests/bench` (`tests/bench/README.md`,
  `docs/ARCHITECTURE.md § The policy benchmark`): stand-in models built from an export, rows and grants generated
  to a chosen size, and a runner that reads the same scenarios under each mechanism and reports statements, SQL
  size, planning and execution time. `make bench-smoke` builds the smallest size on SQLite and fails if a
  mechanism changes what a read returns. Nothing in it is collected by pytest.

## [0.35.2] — 2026-11-18

### Fixed

- **Reading an actor's grant profile no longer costs more for an actor with
  more rows.** 0.35.0 and 0.35.1 read every relationship row that names the
  actor and looked each one up as a possible subject set: 52–95 ms for an
  actor with 25,000 grants and 240 ms for 100,000, once per evaluator scope,
  and at each compile inside a transaction that holds uncommitted relationship
  writes. A consumer that writes one relationship for each record a user
  creates gives its users that many rows. With 100,000 of them a small read
  was slower inside a scope than without profiles.
  - The profile's statement now reads at most 1,000 rows that name the actor
    and 1,000 that name its subject sets, and follows a row as a subject set
    only where the schema allows one.
  - Past a bound, a second statement asks for each relation name that can hold
    stored rows whether a row of that name names the subject, and the profile
    holds that relation on every resource type. Wider than the exact profile,
    never narrower: rows and decisions do not change.
  - An actor in more than 64 subject sets whose rows pass the bound has no
    profile, and its statements are compiled in full.
  - Measured in the registry layout: 100,000 rows, 240 ms to 4–14 ms;
    25,000 rows, 52–53 ms to 7–9 ms. An actor with a few rows reads its
    profile in 0.9–2.2 ms, against 0.5–1.3 ms: the statement is longer.

### Changed

- An actor within the bounds issues one profile statement where 0.35.1 issued
  one; past them it issues two, or three when its subject sets pass the bound.
  Counts pinned for actors with few rows do not move.
- The scale manifest's 16 PostgreSQL 17 cells for the directly granted actor
  and the actor granted through one group hold the new statements'
  fingerprints. Both actors pass the bound. The frozen rescan is unchanged in
  each cell.

## [0.35.1] — 2026-11-18

### Changed

- An actor that holds a grant through a stored subject set (a group or role
  that is granted something) now has a grant profile like any other plain
  subject. 0.35.0 compiled such an actor's statements in full. With the
  planner's bound of 0.35.0 the profiled statements read as fast as the full
  ones at 50,000 messages and 500,000 parts in both storage layouts on
  PostgreSQL 16 and 17.
- **Statement counts change inside an evaluator scope for those actors**, as
  0.35.0 describes for the others: a constant arm the actor cannot hold is
  folded and its witness is no longer issued. Rows do not change.
- The scale manifest's 24 cells for those actors inside a scope hold the new
  statements' fingerprints. The limitations themselves are unchanged: the
  sparse-member listing timeout and the PostgreSQL 17 shared-read rescan of
  proposal 0018.

## [0.35.0] — 2026-11-18

### Changed

- Inside an evaluator scope a statement is compiled for the stored grants its
  actor can hold (proposal 0019, `docs/ARCHITECTURE.md § Actor grant
  profiles`). One statement per scope, actor and database reads which stored
  relations name the actor, directly, by wildcard or through stored subject
  sets; the groups of a stored relation that end at the actor are not compiled
  when no row names them. On a composed host of 129 readable types a member's
  message read went from 1,618 KB of SQL and 1,217 MiB of planner memory to
  523 KB and 694 MiB with the same rows, and a locked write path held its lock
  for 0.7 s instead of 1.8–2.0 s.
- On PostgreSQL a constant arm the profile folds leaves `(SELECT FALSE)` in a
  statement that builds an id set: the planner's bound. It selects no row and
  runs nothing, and keeps each id set planned as large as its table, as the
  full statement plans it. Without it a broad read of 500,000 rows by an actor
  with 25,000 direct grants hit the 30 s statement timeout in the registry
  layout.
- **Statement counts change inside an evaluator scope.** The first read of an
  actor issues the profile's statement; a denied point check issues it again
  before it answers; a read after a library relationship write issues it again.
  A constant arm the actor holds no row for is folded, so its witness
  statement is no longer issued. Outside an evaluator scope every statement is
  as before.
- After a grant written behind the library, a point check in the same scope
  refreshes the profile, and reads after it see the grant. Before the check a
  read may still be narrower, never wider.
- Nothing is left out under a subtraction, in the depth statement or in a
  recursion's convergence test, where a missing arm would admit.
- An actor that holds a grant through a stored subject set (a group or role
  that is granted something) has no profile, and its statements are compiled
  in full.

### Added

- `REBAC_ACTOR_PROFILES` (default `True`). `False` compiles every statement
  without a profile.

## [0.34.1] — 2026-11-11

### Fixed

- `rebac sync` applies a changed package declaration to a row nobody edited.
  Every managed row is `no_update`, and sync refused any change to one
  without `--force-overwrite`, reporting it as `! drift: … (declaration
  changed; --force-overwrite to apply)`; a deployment that runs `rebac sync`
  without the flag kept the permission rules it first installed. A caveat,
  relation or permission row that still holds what the last sync wrote now
  takes the new declaration and its managed record is refreshed, reported as
  `~ updated: <id> (declaration changed)`; rows and records an earlier
  release wrote hash the same and count as unedited. A relation or
  permission the package no longer declares is deleted with its record, as
  `- pruned: stale <model> <type>#<name>`, unless a kept permission of its
  definition names it (`named by kept permission <type>#<name>`) or tuples
  still hold a relation that stores them (`N relationship(s) remain; delete
  them or --prune-stale`), as SpiceDB refuses to drop a relation that
  relationships use; an ordinary sync deletes no tuple. A stale relation that
  only another definition's kept permission names, as an arrow's target
  (`parent->x`), is pruned and that arm grants nothing, so access a backed
  relation gave through it ends. A row edited since the last sync is kept and reported as `! drift: <id> (admin-edited;
  --force-overwrite to apply)`, or stale, `(admin-edited; --prune-stale or
  --force-overwrite to delete)`, so the output names exactly what still needs
  a decision. `--check` writes nothing, reports all of them (a pending change
  as `(declaration changed; sync applies)` or `(no longer declared; sync
  prunes)`) and exits non-zero for any. The writes stay on the 0.33.0 bulk
  path, and one query per package counts the tuples of its stale relations:
  the statements a sync issues do not grow with the declarations it applies or
  the children it prunes or keeps. An ordinary sync never prunes a removed
  definition or caveat (deleting a definition cascades to its admin-edited and
  unmanaged children); they still need `--prune-stale` or
  `--force-overwrite`. `--force-overwrite` overwrites admin-edited rows and
  deletes every stale row, as before, and now lists each row it updates or
  deletes.

### Documentation

- ZED.md no longer says `// @rebac_schema_revision` decides whether admin
  edits survive an upgrade, or that `// @rebac_package` names the managed
  records' package: sync reads neither header, and records the app's
  `AppConfig.name`.

## [0.34.0] — 2026-11-11

### Changed

- A scoped read bounded to the identities it names (`filter(pk=...)`,
  `filter(pk__in=[...])` with at most 256 ids, and `held()` chunks) is kept
  like the general scope. Its identities are bound parameters, in slots rounded
  up to the next power of two, so repeated reads by id no longer recompile the
  permission's predicate. On a composed host, a member's inbox document spent
  about 70% of its time recompiling bounded reads.
- The caveated relations a permission reaches, and the ids a policy names for
  an actor type, are derived once per prepared policy instead of by a schema
  walk in every permission operation. `actor_shape()` takes the policy's
  `CompileProgram`; `predicate.named_ids()` moves to
  `CompileProgram.named_ids()`.

### Fixed

- A constant-arm witness is decided, and remembered, per arm. In 0.33.1 it was
  remembered per permission's whole statement of arms, so a permission whose
  arms are a subset of ones an earlier read had decided (a document's lines
  after the document, for the same fixed roles) ran another witness statement.
  `constant_witness_entries` now counts arms.

## [0.33.1] — 2026-11-11

### Changed

- Evaluator-scoped reads can witness constant grants reached through positive
  field arrows. Own and inherited witnesses reuse the read's caveat
  preparation; a read without an own witness pays at most one extra
  first-read statement per evaluator scope, including with expiration or inside
  a transaction. Pending own and inherited probes share one statement. If a
  `check_access()` first caches a negative own witness, the first list can
  still cost two statements (inherited probe and data); repeats cost one.
  A positive inherited witness selects the live constant recheck alone, with
  live-target membership. It survives library revocations even for fresh
  querysets in the same scope, which can return `[]` despite other target
  grants. An own-witness target read can refresh the shared answer, so results
  depend on read order. This staleness can only deny, never admit extra rows;
  a fresh evaluator scope returns the exact ordinary result.
  Target presence, compile-time TRUE/FALSE handling and backing errors retain
  the ordinary compiler's behavior. Compound actor-shape TRUE targets are
  excluded from witnessing, preserving dangling-FK reads. Version 0.33.1;
  performance acceptance is recorded in proposal 0018.
- Scale checks document two strict pre-existing 0.33.0 limitations, with
  follow-up in [proposal 0018, Known limitations / follow-up](docs/proposals/0018-selective-permission-scopes.md#known-limitations--follow-up):
  eight sparse-member broad-listing timeouts per vendor and 56 PG17 shared-read
  multi-row CTE-rescan cells (including eight outside-evaluator admin cells).
  Bounded timeout cells must retain baseline SQL, parameters and plan; rescan
  cells must reproduce the exact baseline identity and failure. Resolved
  rescans and unrelated failures remain hard failures. Per-cell pytest subtests
  keep the remaining matrix visible; test development now requires pytest 9.

## [0.33.0] — 2026-11-10

### Added

- `rebac.testing.assert_decisions(checks=(), accessible=())` asserts a
  decision table against the active backend. `(subject, action, resource,
  allowed)` rows are decided in one `check_bulk_permissions` call;
  `(subject, action, resource_type, ids)` rows compare the complete
  `accessible` answer as `ObjectRef`s, from wire ids, `ObjectRef`s or resource
  instances. One `AssertionError` lists every row whose answer differs, with
  the expected and the actual answer (a check's `PermissionResult`).

### Changed

- `rebac sync` reads each package's schema rows and managed records once and
  writes its new and changed rows and records in bulk, so the statements it
  issues no longer grow with the rows it writes; a backend that returns no
  inserted keys (MySQL) reads them back with one query per table. Syncing
  1,401 rows from 35 packages onto an empty SQLite store fell from 20,578
  statements and 1.27 s to 856 statements and 0.15 s on a file database
  (1.02 s to 0.13 s in memory); re-syncing the unchanged store fell from 3,768
  statements and 0.68 s to 263 statements and 0.10 s. Ownership records,
  `no_update`, `--force-overwrite`, `--prune-stale`, drift detection and every
  message are unchanged; a package's stale relation and permission lines now
  follow its other drift lines instead of each definition's.

### Documentation

- The `rebac.schema.walker` docstring no longer says `LocalBackend` evaluates
  through the walker: reads are compiled to queries, and `check_new` is the
  walker's one evaluator.

## [0.32.2] — 2026-11-10

### Fixed

- Frozen permission id sets now use Django's compact subquery aliases,
  including the local helpers of recursive role closures. Since 0.32.0,
  freezing before alias assignment repeated full table names throughout
  those helpers. On a representative registry-backed role read on PostgreSQL,
  the recursive fragment returns from 1,734 to 1,288 bytes, byte-identical to
  the 0.31 shape; its shared wrapper/reference saves another 6 bytes. The
  complete read falls from 7,645 to 6,269 bytes with bound parameters rendered.
  Reachability, depth limits, parameter order and sharing across subqueries
  are unchanged. The `rebac_ids_<16 hex>` naming scheme is unchanged, but
  every content-hashed `rebac_ids_<hex>` value changes with the aliased SQL;
  downstream snapshots that pin those names will churn. Non-parametric
  enumeration's ordinal names remain unchanged. The wrapper that keeps a
  recursive helper local to its shared id set remains necessary.

## [0.32.1] — 2026-11-10

### Fixed

- Creating a row through `Model.objects.system_context(reason=...).create()`
  or `.insert(obj)` now honours that bypass when the model's `save()` validates
  unique fields or constraints. Validation previously raised `MissingActorError`
  without an ambient actor; with one, it could raise `PermissionDenied` on a
  gated field or miss hidden duplicates. Validation shares the insertion's
  audit entry. Actor-scoped validation keeps its existing gates.
- Instance `sudo()` now writes one audit row per instance bypass, actor and
  evaluator scope, shared by validation, checks and saves, instead of a row
  per validation step plus another for the save. After a transaction or
  savepoint rollback, the next use writes a replacement row: retrying a save
  after `ValidationError` or `IntegrityError` no longer commits without a
  surviving bypass audit row.
  A long-lived `sudo()` instance used under several actors or evaluator
  scopes now writes one row per actor and scope; 0.32.0 wrote one per
  `sudo()` call regardless of scope.

## [0.32.0] — 2026-11-10

### Added

- `share_id_sets(queryset)` opts a plain SELECT root into sharing permission
  id sets, including roots composed with django-cte's `with_cte`. It returns a
  clone and changes SQL assembly only; REBAC querysets already share.

### Changed

- REBAC SELECTs collect equal permission id sets across embedded scopes into
  one outer `WITH RECURSIVE`, in dependency order. Different bindings of the
  same template keep their nested definitions. Unhooked plain roots and write
  statements retain nested definitions; permission decisions are unchanged.
- Id-set names use `rebac_ids_<16 hex>`, with leading underscores on model-table
  collisions, instead of `rebac_ids_<n>` with a trailing collision suffix.
  Parametric statements use template-signature prefixes; non-parametric
  enumeration statements use local hexadecimal ordinals, so actor and clock
  values do not change their SQL text.
- Parametric permission embeddings share one application-clock instant sampled
  when the outermost SELECT starts compiling. Enumeration's non-parametric
  branches still bind their predicate clock while building the branch and
  their policy-fence clock during SQL compilation.
- Row-independent one-object recursive closures are hoisted as id sets;
  their recursive helpers stay inside those definitions.
- The django-cte dependency range narrows from `>=5,<6` to `>=5.0.1,<5.1`.

### Fixed

- A plain django-cte queryset embedding a sudo REBAC subquery now audits its
  bypass when the statement executes. In 0.31.5, merely rendering that query's
  SQL wrote an audit row.

### Upgrading

- Consumers pinning `django-zed-rebac<0.32`, including Angee, must raise their
  upper bound to adopt this release.
- Projects requiring `django-cte>=5.1` conflict with this release's dependency
  range.
- SQL snapshot tests matching `rebac_ids_<n>` or the old collision suffix must
  accept the new names and the outer `WITH RECURSIVE` shape.
- A different django-cte 5.0.x patch release that changes the rendering this
  release validates fails closed with `SchemaError("django-cte changed …")` on
  the first affected statement; stay on the tested 5.0.1 until REBAC certifies
  the newer patch.

## [0.31.5] — 2026-11-07

### Changed

- Behaviour change of a public helper: `live_backed_resource_types` returns
  fewer types, and the decision cache keeps answers about every resource type
  none of whose decisions reads a model column. The helper follows what
  the compiler evaluates: a subject set's relation, an arrow's relation and
  its target on each subject type, a constant's target. A relation that
  admits a subject directly compares its id and reads nothing of the
  subject's type, so a model-backed relation of the user type no longer makes
  live every type that admits users, only those whose policy follows an arrow
  or a subject set to it. A constant with filters, which is tested on the
  object's row, is a seed of the public helper too; the backend already
  treated it as one.
- More types are therefore cached for an evaluator scope. A cached
  `PermissionEvaluator.check()` answer (also behind `check_field_access()`) or
  field-visibility answer can stay wider than the database until the scope ends:
  after a revocation written outside this process's tuple writes (another
  worker, raw SQL), it keeps granting while `check_access()` and reads see the
  revocation. Long scopes (Celery tasks, subscriptions) are the most exposed;
  see Known limits in ARCHITECTURE.md.
- In an application whose user type carries a model-backed relation, inside
  an evaluator scope outside a transaction, an actor who holds a constant arm
  now pays one witness per request instead of one per read, other actors'
  scopes leave the constant arms out, and check answers and field visibility
  about the types that never read the relation are kept for the request.
  Measured on SQLite on a console-like policy with such a relation, four
  scoped reads and three checks per actor (statements, SQL bytes): an
  administrator 11, 24,778 before and 8, 17,989 after; a member 9, 357,534
  before and 9, 354,518 after.

### Fixed

- A queryset `sudo()` or `system_context()` call is audited once per actor
  and evaluator scope (the request; outside one, once per actor), at the first
  top-level evaluation or write of any queryset derived from it. Each derived
  queryset (`filter()`, `get()`, `count()`, `update()` …) wrote its own row
  when it was derived before the first one executed, so a job that read and
  wrote through one `system_context(reason=…)` queryset wrote a row per
  statement. A class-level queryset cloned per request is still audited in
  each request, with its actor, and a row written in a transaction that rolls
  back, or in a rolled-back savepoint, does not count: the next use writes it
  again. Embedded bypasses are still audited with each statement that
  executes them. A queryset that `scoped()` pins inside a `sudo()` block is a
  bypass of its own.
- A queryset embedded inside a `sudo()` block in an annotation (`Subquery`,
  `Exists`) or as a lookup's value (`pk__in=`) keeps the block's bypass after
  it closes, and its executions outside the block wrote no audit row; each
  statement that executes it outside a block now audits it, as a `scoped()`
  capture is. A condition (`filter(Exists(...))`) is resolved again when its
  statement compiles, so it is scoped and audited where it executes. A queryset evaluated inside a block and embedded in a
  `Subquery` after it kept that evaluation's bypass; its scope is now decided
  where it is embedded, as a lookup or a write on it already was. Embedding
  it where no actor is present therefore raises `MissingActorError` in strict
  mode, where it bypassed silently before.
- The evaluator remembered whether an actor holds a permission's constant
  arms per statement and actor, not per database alias: within one evaluator
  scope, a read on another alias reused the answer decided on the first, so an
  actor holding the arm on that alias alone read too few rows there. The
  answer is now kept per alias.

### Documentation

- A scope prepared while the answer that its actor holds no constant arm was
  kept leaves the arms out when it renders after a tuple write that grants
  one, as a prepared scope omits a new caveat instance; a scope built after
  a tuple write through the library decides the witness again.
- Known limit: within one evaluator scope, after a write that does not go
  through this process's tuple writes, a scoped read and a check of one actor
  can disagree until the scope ends; the read is the narrower, but a cached
  `PermissionEvaluator.check()` answer can be the wider.

## [0.31.4] — 2026-11-07

### Changed

- Inside an evaluator scope, a witness statement decides whether the actor
  holds one of a permission's constant arms (`admin->member` over a
  `rebac:const` relation); the evaluator remembers the answer for the
  request. An actor who holds one reads, and is checked by, a statement of
  those arms alone, which evaluates them when it runs: on a console-like
  policy an administrator's read falls from 47,920 to 2,224 bytes. Every
  other actor pays one witness statement per request. Outside an evaluator
  scope nothing changes.
- A remembered answer is kept as such only where the decision cache may keep
  a decision: never inside a transaction (including `ATOMIC_REQUESTS` and
  Django's `TestCase`), for a type whose arms reach a model- or
  attribute-backed relation (a model-backed relation on the user type reaches
  nearly every type), or while the schema declares any expiring relation, nor
  for a call with an explicit `consistency` or `at_zookie`. There, an actor
  who holds a constant arm is decided again at each read and check, so still
  reads the short statement, and an answer that the actor holds none selects
  the full statement.
- Where the answer that an actor holds no constant arm may be kept, that
  actor's scope statements leave the arms out, and with them the union branch
  that listed every row of the model: a read of one parent's children no
  longer scans the child table. Point checks keep every arm.
- Measured on SQLite on a console-like policy, three scoped reads and three
  checks per actor (statements, SQL bytes): outside an evaluator scope an
  administrator 6, 265,861 and a member 7, 307,337; inside one where the
  answer may be kept 7, 15,765 and 8, 307,387; inside one within a
  transaction 9, 20,291 and 8, 309,666.

## [0.31.3] — 2026-11-07

### Fixed

- `rebac sync` reported every changed declaration of a managed row as
  `! drift: … (admin-edited; …)`, though it never compared the row with what
  the last sync wrote. A row that still holds the last synced payload is now
  reported as `(declaration changed; --force-overwrite to apply)`, and only a
  row that differs from it as `admin-edited`. Sync still applies neither
  without `--force-overwrite`: a managed row is `no_update` (as in 0.30.2).

## [0.31.2] — 2026-11-06

### Fixed

- Permission statements no longer repeat their id sets. Each distinct id set a
  statement reaches (an arrow's targets, a subject set's members) is one CTE of
  the statement, built with django-cte, and selected by name wherever it
  occurs; the compiler also builds a node once whatever arm reaches it, unless
  a recursion or alias cycle in its reach makes the path matter. A statement
  carries a `WITH` clause only when it nests an id set. This replaces 0.31.1's
  SQLite-only CTE for every third nested id set.
- On an application console policy (about 150 types, a thousand arrows) the
  largest statement shrinks from 2.7 MB to 255 KB, and a console read's SQL
  from 4,411 to 1,139 KB (inbox), 13,115 to 3,395 KB (transcript), 5,562 to
  804 KB (person) and 2,797 to 249 KB (projects). Each occurrence of an id set
  is Django's own selection from its CTE, about 4.5% more statement text than a
  hand-written `SELECT *` would be; no statement text is written by hand.
- Known limit: one statement still serves every actor of a shape, so an
  actor whose constant facts would prune the policy (an administrator's
  `admin->member`) reads the full statement: such reads stay larger than on
  0.30, which decided those facts per actor before compiling.
- `RebacManager.get_queryset()` is runtime-only again, as in 0.30, so type
  checkers see Django's own getter. With a Django plugin that types that getter
  from the `from_queryset` queryset class, a `from_queryset` manager keeps its
  own queryset type. Under upstream django-stubs 6.1 the getter is
  `QuerySet[M, M]`, as in 0.30, where 0.31.0 and 0.31.1 declared
  `RebacQuerySet[M]`: code that chains REBAC queryset methods on
  `manager.get_queryset()` calls them on the manager or narrows the type. The
  related-manager actor pin lives in a typed helper, so its body is type
  checked.

## [0.31.1] — 2026-11-06

### Fixed

- On SQLite, a scoped read over a wide policy failed with `Expression tree is
  too large (maximum depth 1000)`. SQLite adds up the expression depth of every
  subquery nested in a WHERE clause while it resolves a statement, and inline
  compilation nests the id set of each arrow and subject set inside the next,
  so the depth grew with the square of the longest arrow chain. On SQLite the
  outermost of every run of three nested id sets is now a statement-local CTE;
  a CTE's body does not count toward the depth of the expression that selects
  from it, so the depth grows with the chain's length. PostgreSQL and MySQL
  statements are unchanged.

## [0.31.0] — 2026-11-06

### Breaking

- `LocalBackend` is the only backend. The `Backend` base class and the
  `SpiceDBBackend` stub are removed, with the `spicedb` extra; `rebac.Backend`
  and `rebac.SpiceDBBackend` no longer exist. `REBAC_BACKEND` accepts only
  `"local"`.
- The `REBAC_SPICEDB_ENDPOINT`, `REBAC_SPICEDB_TOKEN`, `REBAC_SPICEDB_TLS` and
  `REBAC_SPICEDB_AUTO_WRITE_SCHEMA` settings and their checks (`rebac.E002`,
  `rebac.W101`) are removed.
- `PermissionEvaluator.accessible()` and its cache are removed; the evaluator
  caches `check()` answers and field visibility. `LocalBackend.accessible()`
  still enumerates.
- `django-cte` (`>=5,<6`) is a required dependency. Django stays `>=6.1,<6.2`.
- `RebacManager.raw()` is gone; `raw()` stays on the queryset, which Django
  also exposes on the manager.
- A related manager scopes its fresh queryset to its source instance's pinned
  actor, never its sudo pin, instead of the ambient actor. An instance loaded
  through `with_actor()` or `as_user()` carries that actor into every relation
  read from it: a list loaded once for a service actor and reused under a
  per-user `actor_context()` (a Celery task, a cache) returns the related rows
  the service account may read, not the user's. Load the rows for the user, or
  read the relation through an explicitly scoped queryset.
- `PermissionEvaluator.stats()` has no `accessible_entries` key; it reports
  `visibility_entries` and `visibility_ids` for the field-visibility memo.
- `LocalBackend.held()`, `held_many()`, the bulk write gates and the
  `rebac_select_related()` guards count a depth-uncertain id as not held
  instead of raising `PermissionDepthExceeded` as `check_access()` does.
- `iterator()` is lazy: rows stream chunk by chunk instead of being read in
  full before the first one is returned. Its actors, like `aiterator()`'s, are
  resolved where it is called.

### Added

- `rebac.permission_expression(model, action, *, actor)`: a lazy Boolean
  Django expression for whether an explicit actor holds an action on each
  row. It never takes authority from an ambient actor or sudo; its policy
  binds when its SQL is compiled.
- `rebac.is_sudo()` is exported: whether ambient `sudo()` or
  `system_context()` is active.
- `LocalBackend.held()` checks supplied candidate ids, one statement per
  chunk of stored rows; `LocalBackend.held_many()` does so for several
  permissions of one type, deciding equal permissions once.

### Changed

- Permission scopes compile inline. Arrows, actor-side subject sets, fixed
  objects and row membership stay predicates of the statement and are read
  when it executes. The decided rows and sets kept per evaluator scope
  (proposal 0017, now superseded) and the connection observer are removed.
- A queryset scope pins its policy and caveat verdicts when its queryset owner
  builds it; rendering it reads nothing. Four named exceptions do database
  work at render: (a) `permission_expression` reads the policy and the
  caveat-verdict rows when its SQL is compiled, by design; (b) the field-read
  guard reads the schema revision when an actor-scoped subquery renders inside
  a plain outer query with no evaluator scope open; (c) the embedded-bypass
  audit writes its row at render for a statement whose query class REBAC does
  not hook (Django's insert query, the delete query of a collector fast delete,
  and a plain Django queryset's statement whose REBAC subquery Django resolves
  only while compiling it); (d) a REBAC queryset that Django resolves only
  while compiling the outer statement (a `Subquery` in `ORDER BY`, a REBAC
  `Subquery` as an INSERT value) builds its scope then, reading the schema
  revision (unless an evaluator scope pins it) and the caveat-verdict rows.
- Recursion lowers to recursive CTEs where the columns allow it. Stored
  subject-set membership (nested groups) is followed to a fixed point inside
  the statement, data cycles included, however many sets hold the actor.
  Lower-bound paths over integer keys, tuple closures from one object and the
  tuple hierarchies of queryset scopes and enumeration use a finite CTE bounded
  by `REBAC_DEPTH_LIMIT`.
- Inside an atomic block, each permission operation reads the schema revision
  once and pins it for that operation only.
- A scoped read that names its rows (`filter(pk=...)`, `filter(pk__in=[...])`
  with up to 256 literal integer ids) is bounded to those rows.
- An embedded `sudo()` or `system_context()` queryset is audited once per entry
  and reason when its enclosing statement executes, never when it is only
  rendered.
- Gated fields of a materialised batch are decided together, one statement per
  distinct permission over the fetched ids, and memoised within an evaluator
  scope when the check cache could keep the answer.
- A delete checks every resource model its cascade reaches for `delete` as one
  batch, before any row is removed.
- `rebac.actors.resolve()` owns actor precedence for querysets, instances,
  relations and gates; one check validates every sudo and one emitter writes
  every bypass audit. `with_actor()` re-pins the protected prefetches that
  inherited the root's actor. `relation_actor()` still returns a `SubjectRef`
  or `None`.
- Bulk write gates and `rebac_select_related()` guards check the affected ids
  instead of enumerating the accessible set.

### Fixed

- `iterator()` and `aiterator()` stamp each chunk with the queryset's pinned
  actor before Django prefetches it, so a prefetched related manager reads that
  actor instead of the ambient one, and guard selected related rows with the
  actors resolved where they were called: a streaming response consumed after
  its actor context closed, or under another ambient actor, neither raises
  `MissingActorError` mid-stream nor admits related rows by another actor's
  grants.
- An expired timed override no longer disables policy caching, and a statement
  compiled under a deadline fence is not reused by a policy selected on the
  other side of that deadline.
- An UPDATE whose key pre-select executes a nested `sudo()` queryset audits it
  even when the UPDATE then finds no row.

## [0.30.1] — 2026-11-06

### Changed

- `RebacManager`'s actor verbs (`with_actor`, `as_user`, `sudo`, …) are
  Django's own `from_queryset` methods; the manager declares them for type
  checkers only. Under mypy, `get_queryset()` on a
  `RebacManager.from_queryset(...)` manager keeps the custom queryset type,
  which replaces the 0.30.0 advice to call the verbs on the manager rather
  than through `get_queryset()`. A manager whose `get_queryset()` does not
  return a `RebacQuerySet` gets `AttributeError` from the verbs instead of
  the `TypeError` `_rebac_queryset` raised.

### Fixed

- The field read and write gates (`read__<field>`, `write__<field>`), the
  bulk `update()` gate included, fail closed when the schema cannot be read:
  a custom backend without a working `schema()` raises `ImproperlyConfigured`
  on field-gated reads and writes, and an exception from `schema()`
  propagates. Before, either case left every field gate unenforced.
- Importing `rebac.backends` before app population no longer imports
  `django.contrib.auth.base_user`.

## [0.30.0] — 2026-10-28

### Changed

- **Django 6.1.** The package requires Django 6.1.x (`django>=6.1,<6.2`) and
  django-stubs 6.1.x; Django 6.0 is no longer supported. The verified private
  hooks: `Model.from_db` (now takes `fetch_mode`), `QuerySet._clone`,
  `_fields`, `_merge_known_related_objects`, `_iterable_class`,
  `_result_cache`, `_fetch_all`, `Manager._queryset_class` / `_hints`,
  `Model._get_unique_checks` / `_perform_unique_checks`, and
  `ModelAdmin.get_actions` (now takes `action_location`). Database floors
  follow Django: PostgreSQL 15, MySQL 8.4 (the vendor contract runs
  `mysql:8.4`), SQLite 3.37.
- The `mypy` and `django-stubs` fork pins are gone: development uses the
  PyPI releases (`mypy>=2.4`, `django-stubs>=6.1,<6.2`). Under upstream
  django-stubs, `get_queryset()` on a `RebacManager.from_queryset(...)`
  manager is typed as Django's `QuerySet`, not the custom queryset; the
  manager's verbs (`with_actor`, `as_user`, ...) keep the custom type, so
  call them on the manager rather than through `get_queryset()`.
- Django 6.1's database-level `on_delete` options (`DB_CASCADE`,
  `DB_SET_NULL`, `DB_SET_DEFAULT`) run inside the database: the collector
  skips those rows, so they send no `pre_delete` / `post_delete` and pass no
  gate. A row `DB_CASCADE` removes gets no identity cleanup; a column
  `DB_SET_NULL` or `DB_SET_DEFAULT` changes is written without the `write`
  check of invariant 5d. Pinned as an expected failure for proposal 0011;
  use the Python-level `on_delete` options on relations the policy reads.
- A `None` value in a backing's `filters` compared with a whole `JSONField`
  column means SQL NULL, as on every other field: the stored lookup is
  spelled `isnull` (an explicit `exact` folds into it), and the candidate
  projection already cast it that way. Django's `=None` on the column meant
  the JSON scalar `null` and is deprecated in 6.1 (it becomes SQL NULL in
  Django 2028); a `null` at a key inside the column (`"data__flag": null`)
  keeps its JSON meaning.
- The `drf` extra requires djangorestframework 3.18 (3.17 imports a helper
  Django 6.1 removed).

### Fixed

- Migration `0004` no longer uses a `None` exact lookup on a `JSONField`
  (deprecated in Django 6.1; `isnull` is the stored meaning).
- Combined id-set queries (recursive closures, kept-row unions) clear their
  ordering: Django 6.1 applies a model's default ordering to a combined
  query, which an id projection cannot sort by.

## [0.29.0] — 2026-10-28

### Added

- `rebac sync --prune-stale` retires stale package-owned policy: removed
  packages, removed permissions files, removed definitions, relations,
  permissions and caveats. It never overwrites live `no_update` edits and
  never selects unmanaged schema; retiring a managed parent definition uses
  Django's cascade for its children. It deletes the tuples naming a retired
  definition (either end), relation (as relation or subject relation) or
  caveat, and in registry storage the resource rows of a retired type, in the
  same policy transaction, on the relationship write alias (a policy alias
  that is not that alias is refused). It reports the tuples per retired
  fragment, preserves transferred source ownership, supports `--package` and
  read-only `--check`, and requires confirmation or `--yes` before writing.
- Public `model_identities(model, instance)`, `user_subject_type()`,
  `proposed_forward_relationships(...)` (the create gate's own candidate
  projection, formerly private), `rebac.field_visibility.redacted_fields(instance)`,
  and `Relationship.objects.referencing(identities)` in both storage modes,
  shared with the library's own deletion cleanup.
- System check `rebac.E024`: a `RebacMixin` model with a resource type whose
  default manager does not return a `RebacQuerySet`. Django's admin, model
  forms, related managers and `validate_unique()` read rows through
  `_default_manager`; a plain manager there leaves those reads unscoped with
  no `MissingActorError`. **Breaking for such a model:** the check is an
  error, so `migrate` and `check` stop until `objects` derives from
  `RebacManager` (or the model drops `RebacMixin`).
- `RebacManager[M]` and `TrackedManager[M]` are generic in their model;
  `RebacManager.from_queryset(...)` keeps a custom queryset's methods and type
  under mypy, and pyright sees every actor verb on `Model.objects`. A
  consumer-shaped sample (`tests/typing/`) runs under both checkers in tier 1.

### Changed

- Model uniqueness and constraint validation compare other rows with every
  row visible only after the save gate admits the candidate: a denied write
  can no longer learn whether a value it cannot read is taken. A refused
  candidate is still validated, as the actor alone (its readable rows, no
  ambient bypass, gated fields left out), so a duplicate the actor can see
  and a `CheckConstraint` remain form errors. The decision is taken once per
  outermost `full_clean()` or direct `validate_unique()` /
  `validate_constraints()` call (a `ModelForm` makes the direct calls), and
  `check_save()` rehearses the model's own `save()` to reach it; while it
  runs, the decision is pending. The elevated step's audit row names the
  instance's actor. Which rules count as cross-row follows Django's own
  checks; a `CheckConstraint` alone triggers no rehearsal.
- Development tools are a PEP 735 dependency group, not a published `dev`
  extra: `uv sync --extra caveats --extra drf --extra strawberry` (or
  `make install-dev`) installs them; the database drivers are the `postgres`
  and `mysql` groups. `mypy` and `django-stubs` are pinned to reviewed forks
  under `[tool.uv.sources]` until upstream releases carry the
  manager-inference fixes; the pins never reach the wheel. CI syncs with
  `--locked`.

### Fixed

- On MySQL, a text identity whose field has its own internal type (a
  `SlugField`) was cast with `CAST(... AS varchar(64))`, which MySQL refuses;
  every compiled read of such a type failed with error 1064, and the nightly
  vendor contract had failed since 0.25.0. The column side of a text identity
  is now cast as the plain `CharField`/`TextField` type of its length, which
  Django spells correctly on every vendor.

- A model whose `Meta` inherits the injected `_rebac_base` option keeps a
  base manager declared by another parent, including a concrete multi-table
  parent; the inherited fallback no longer masks that manager's write policy.
- A queryset fetch shares one schema snapshot between projected-field guards,
  SQL compilation and nested prefetches; guarded subqueries no longer read
  the stored policy revision twice during one fetch.
- A sliced Boolean combination (`qs[:n] | other`, `^`) keeps the left
  operand's actor, projection and queryset class, and Django's bounded
  pk subquery for the sliced operand is not a use of that operand's own
  actor: a sudo operand writes one bypass audit row per evaluation and none
  once the combination is rebound, and an operand without an actor is not
  an error. Before, the left-sliced case raised and the right-sliced case
  kept the wrong actor.
- `RebacManager.raw()` refuses a getter that returns a plain queryset with
  `TypeError` instead of an `assert`.
- The E009 error for a field backing that does not resolve names the reason.

## [0.28.0] — 2026-10-16

### Changed

- A bulk `update()` or `delete()` under an actor acts only on the rows its
  queryset's scope admits (its action, `read` by default), the rows
  `count()` counts. A row the actor cannot read is no longer part of the
  statement: it is neither checked nor written. Before, a hidden row that
  matched the filter made the call raise `PermissionDenied` ("row outside
  actor scope") while the same call returned `0` when nothing matched, which
  told the caller that a row they cannot read matches the filter (#42).
  Among the rows in scope the write is still all-or-nothing: a readable row
  the actor may not write still refuses. The rows in scope are selected by
  primary key, checked, and written by key, 5,000 per statement; a cascade
  that reaches a row outside them checks that row as an instance delete
  does. A caller that relied on the refusal for rows it cannot read now gets
  the count of the rows written. `bulk_update()` writes through `update()`:
  an object the actor cannot read is skipped and not counted, where the call
  used to refuse.

### Fixed

- `.distinct(*fields).update()` under an actor raises `TypeError`, as
  Django's `delete()` does. Django's UPDATE writes every matching row while
  `DISTINCT ON` selects one per value, so on PostgreSQL the write checked one
  row per value and wrote all of them.
- A bulk `update()` or `delete()` on a scope with no actor (an aggregate
  scope outside any actor) raises `MissingActorError`.

### Documentation

- `check_save()`: its verdict covers the fields the save writes. Without
  `update_fields`, `save()` leaves the fields redacted at load out of the
  write, even when they were assigned, so the check passes without them. A
  caller that validates after a passing check with more access than the
  actor (unique or constraint checks under `system_context`) excludes the
  fields the actor may not read (`denied_read_fields()`) from that
  validation, or it answers for values the actor can neither read nor write.

## [0.27.3] — 2026-10-14

### Fixed

- A point check (`check_access()`, `has_access()`, `check_bulk_permissions()`)
  on a row of a polymorphic edge, a type whose relations a
  `GenericForeignKey` backs, compiled every target type's permission into one
  statement. With several deep target types it grew past SQLite's
  expression-depth limit (`Expression tree is too large (maximum depth
  1000)`), and on every database it was larger than needed. When the
  permission reaches such a relation, the row's content types are now read
  first (for a bulk check, one statement per chunk and resource type) and
  only the arms of those types are compiled; the statement re-reads them, so
  a row whose target changed in between selects nothing.

## [0.27.2] — 2026-10-14

### Fixed

- An exclusion inside an exclusion, evaluated at an identity that is not a
  row of the type's model, raised `FieldError: Cannot resolve keyword ...`.
  Each exclusion there is a subquery whose reference to the identity reaches
  out of it, and the inner one reached one level too few. Every path that
  evaluates at such an identity was affected: `accessible()` and the bulk
  write guards built on it, on the ids that tuples name (`read = (owner +
  reader) - conceal` with `conceal = hidden - keeper`), and point checks and
  queryset scopes through a stored arrow or subject set (`read = reader -
  folder->withheld` with `withheld = hidden - (keeper - x)` and a stored
  `folder` relation), recursive tuple seeds and constant targets. The
  reference now reaches the identity itself (`OuterRef(OuterRef(...))`),
  however deep the exclusions nest.

## [0.27.1] — 2026-10-12

### Added

- `instance.check_save(*, using=None, update_fields=None)` on `RebacMixin`
  and `RebacTrackedMixin` instances: the verdict the save gates reach for
  `save()` with the same arguments, without writing. It runs `save()` itself
  (the model's override, Django's preparation, the gates: the create
  candidate check, or `write` with `write__<field>` on changed fields,
  moving edges, expression reads, redacted writes and the backed-edge gate)
  inside a transaction it rolls back, and stops before Django writes the
  instance. `HAS_PERMISSION` or `NO_PERMISSION` with the denial's reason,
  even when an override swallows the denial. Nothing is audited inside it;
  the instance's own bypass is audited once, by the check. Other instances
  an override saves get back their primary key and state. Effects outside
  the rolled-back transaction (another alias, anything outside the
  database) run as in `save()`. A caller that
  validates with more access than the actor (unique checks under
  `system_context`) asks it first, so validation never answers for a write
  the gates would refuse.

## [0.27.0] — 2026-10-12

### Changed

- `instance.check_access("create")` and `has_access("create")` on an
  unsaved instance evaluate that candidate through `check_new()`, with the
  relations its fields and `proposed_relationships()` give it, as `save()`
  does. They answered whether the actor could reach any row of the type, so
  `create = folder->write` denied an actor who may write the candidate's
  folder and would be allowed to save it. A caller can now check a create
  before validating the instance (`full_clean()`). The answer can be
  `CONDITIONAL_PERMISSION`, and the check raises what `save()` raises for
  the candidate (an invalid field value, an unavailable related row,
  `SchemaError` or another error from `proposed_relationships()`): clean the
  fields first. Other actions on an unsaved instance are unchanged.

### Added

- Decided rows are kept within an evaluator scope (proposal 0017). The rows a
  scope selects behind its arrows (a file's message part, message, thread,
  channel; a folder's parents) were decided again by every statement; inside
  `ActorMiddleware` or `evaluator_scope()` a later statement of the same
  actor, context and permission now binds the kept sets after one statement
  confirms they still hold. On a consumer's page with four statements over
  one type, the 88 decision queries become, by count, 22 decisions and three
  confirmations. Kept sets are lower bounds, witnessed in every statement as
  before, and are dropped on any statement other than a plain `SELECT` the
  scope sees on its connection, a savepoint, a transaction boundary or a
  tuple write. The library's own audit insert (an audited `sudo()` between
  two reads) drops neither the kept sets nor the scope's schema pins. A write the scope cannot see (another process, a driver
  cursor, another alias) can hide a newly readable row until the scope ends;
  call `current_evaluator().invalidate()` after one.
  `accessible(consistency=Consistency.FULLY_CONSISTENT)` decides afresh.

- `RebacQuerySet.readable(field)` (also on the manager): a gated field as the
  queryset's actor may read it, the column where the actor holds
  `read__<field>` and `NULL` elsewhere. The field read guards accept it in a
  filter, an ordering, a grouping or a selection for that actor in a query
  of the same model, so a query that needs a gated field under an actor
  whose access depends on the row uses it instead of the column. Used in a
  query of another model it raises `ValueError`; it names a field that is not
  a relation.

### Fixed

- Field read gates: a filter, exclusion, grouping, ordering or
  `distinct(*fields)` on a `read__<field>`-gated column revealed the hidden
  value under `"redact"` and `"omit"` (issue #40): the database matched,
  grouped and sorted on the real value before redaction ran, so the rows
  returned, their count and their order told the caller what the field held.
  Under an actor such a query is now refused with `PermissionDenied`, on the
  queryset's own model, on joined models (including the `NOT EXISTS` of an
  `exclude()` across a to-many relation) and in every operand of a set
  combination: on iteration, `get()`, `count()`, `exists()`, `aggregate()`,
  `explain()`, subqueries, and before `update()` and `delete()` select their
  rows. The ordering is read as Django's compiler emits it and kept where
  Django keeps it: the model's default ordering counts, an ordering by a
  relation counts as the related model's default, and a sliced count or
  aggregate keeps its ordering. `count()` and `exists()` now also check what
  the query selects when its rows are distinct, grouped or combined. An
  actor whose permission on the field holds on every
  row of the type (an administrator role) is not refused, in a clause or in
  a selection. Hand-written SQL in a filter or an ordering is refused under
  an actor, as in a selection.
- Field read gates: a queryset used as a subquery escaped the guard when its
  scope had been applied before it was embedded (`scoped()`, or an
  evaluation that was refused), and a queryset given to a lookup
  (`pk__in=queryset`, `body__in=queryset.values("title")`) always did, so it
  could select a gated column for the outer statement to compare or return.
  Every actor-scoped subquery is now checked for what it selects, filters,
  groups and orders on.
- `grants_all()` held for a permission with an exclusion on the row, such as
  `(owner + admin->member) - blocked`, because the empty id names no
  `blocked` tuple. Field redaction then showed the field on a row the actor
  was blocked on. It now does not hold for such a permission; the field is
  decided row by row. Any exclusion in the permission does this, even one
  whose right-hand side cannot depend on the row.

### Upgrade

- `Model(...).has_access("create")` used as a model-level "may this actor
  create any row?" probe now asks about that empty candidate. Ask the model
  level explicitly: `user.has_perm("app.add_model")` through `RebacBackend`,
  or `backend().check_access(subject=..., action="create",
  resource=ObjectRef(resource_type, ""))`.

- A query that filters, groups or orders on a gated field under an actor
  whose permission on that field depends on the row now raises, as do
  `count()` and `exists()` over distinct, grouped or combined values of
  such a field. Filter on
  another column, or run it under `sudo(reason=...)` where the caller is
  entitled to the field, or use `queryset.readable(field)`, which is the
  value redaction shows. A model whose `Meta.ordering` names a gated field
  can no longer be listed, or used as a sliced subquery, by such an actor without
  an `order_by()` on another column or an empty `order_by()`; a related
  manager's `set()` over such a model is refused too. Unique validation of a
  model form (`validate_unique()`, a `UniqueConstraint`) or a
  `ModelChoiceField(to_field_name=...)` on a gated field raises
  `PermissionDenied` from `is_valid()` under such an actor rather than a
  validation error.
- Hand-written SQL in a filter or an ordering (`extra(where=...)`,
  `extra(order_by=...)` naming a table column, `RawSQL`) is refused under an
  actor whenever field read enforcement is on, on every model, including
  models that declare no `read__` permission. Run it under
  `sudo(reason=...)`.

## [0.26.0] — 2026-10-06

### Added

- Relations backed by a `GenericForeignKey`
  ([proposal 0016](./docs/proposals/0016-generic-foreign-key-backings.md)).
  A field backing may end in a `GenericForeignKey` of the declaring model;
  the relation keeps one subject type and holds the edges whose content type
  is that type's model. A polymorphic edge declares one relation per target
  type and writes its `create`, `delete` and `read` over them, and the
  existing gates and scopes apply: bulk and queryset writes, sudo and pinned
  actors included. An edge to a type no relation names, to an untyped model,
  to a non-canonical content type or to a row that is gone grants nothing
  and is refused under an actor.
- `rebac.generic_target(row)` and `rebac.GenericTarget`: the content type,
  object id and `ObjectRef` an edge stores for a row. A proxy is its concrete
  row; a multi-table child is its topmost ancestor with a resource type.
  `GenericTarget.lookups(model, name)` gives the filter keywords for an edge
  model's `GenericForeignKey`.
- `rebac.check_permission(action, resource, *, actor=None, context=None)`:
  the function form of `@require_permission`. An explicit actor is asked
  first, then ambient sudo answers `HAS`, then the current actor; with none,
  `NoActorResolvedError`. `resource` is an `ObjectRef` or a model instance; an
  instance with a pinned actor or sudo answers as its own `check_access`.

### Changed

- Under an actor, a write that changes the content type or object id of a
  `GenericForeignKey` backing is refused: an instance save whose values
  differ from the stored row, and a queryset update (scoped, or through the
  base manager as a `GenericRelation` manager's `add()` and `set()` do) that
  names either column. An edge is deleted and created, never moved.

### Upgrade (for an app that hand-rolls checks on polymorphic edges)

1. Declare one relation per target type on the edge's definition,
   `relation party: parties/party // rebac:field=target`, and write the edge's
   `create`, `delete` and `read` over them. A type's model must be its own
   canonical model and its identity its primary key (`rebac.E009`).
2. Store targets with `rebac.generic_target(row)`; a helper that computes the
   canonical target can be removed or kept as an alias.
3. Remove the hand-written target checks and the `system_context` around
   edge inserts and deletes; create and delete edges under the actor.
4. List a record's edges with the scoped edge queryset filtered by
   `generic_target(record).lookups(Edge, "target")`.
5. Move an edge by deleting it and creating a new one.

## [0.25.3] — 2026-10-02

### Fixed

- A bulk check no longer decides an actor's stored sets twice. The
  evaluator scope dropped every kept decision when it reached 512 entries,
  including those just made for the chunk being answered, and each was then
  decided again alone: 24 expansion statements instead of 12 for 600 items.
  Each item is now answered with the decision made for its chunk, and the
  scope keeps up to `REBAC_EVALUATOR_CACHE_SIZE` decisions, least recently
  used dropped first.
- The projection guard runs once per evaluation of a queryset: reading a
  result already fetched (`list(qs)` asks for the length, then iterates)
  does not run it again. It reads the schema once, not once per selected
  column.
- A gated write reads the policy revision once, not twice, when the schema
  lives on the written alias.

## [0.25.2] — 2026-10-02

### Fixed

- A many-to-many prefetch onto a rebac model under an actor was refused with
  "Cannot select hand-written SQL" when field read enforcement is on. Django
  selects the prefetch's join key through `extra(select=...)`, which the
  rule added in 0.25.0 took for hand-written SQL. The join key is now
  recognised by its structure (a foreign key column of the through model
  that the statement joins, selected as Django writes it); any other
  `extra()` selection is still refused under an actor.

## [0.25.1] — 2026-10-02

### Fixed

- A permission that inherits through a self foreign key (`p = base +
  parent->p`) on a multi-table child model raised `TypeError: Field 'id'
  expected a number but got ResolvedOuterRef(...)` before any SQL ran, for
  every check and scope that reached it. The key of such a model is its
  parent link, a relation field, and Django's `__in` lookup on a relation
  field converts each list entry as a plain value. The ancestor chain is now
  compared through an explicit `In` lookup, which accepts expressions.

## [0.25.0] — 2026-10-02

`LocalBackend` compiles permissions to queries over the application's own
tables and the tuple table
([proposal 0015](./docs/proposals/0015-permissions-compiled-to-queries.md)).
It no longer keeps a derived permission index: the library stores no row per
application row, and nothing is built, rebuilt or verified. Authorization
rules and the names exported by `rebac` are unchanged. The specification is
[ARCHITECTURE.md § Compiled permissions](./docs/ARCHITECTURE.md#compiled-permissions--the-localbackend-read-path).

### Breaking

- **No build step.** A permission is read from the model columns and the
  tuple table when its statement runs. Field-, attribute- and const-backed
  relations come from the columns; stored relations from tuples. A model
  write, a tuple write, a fixture load, a raw SQL write and a bulk write are
  all visible to the next read with no command run. `rebac sync` only writes
  the stored schema rows and publishes a policy revision. Until the first
  sync, reads are closed.
- **Recursion is bounded by `REBAC_DEPTH_LIMIT`** (default 8) on persisted
  reads again; 0.23.0 to 0.24.2 answered at any depth. Within the bound a
  point check answers. A point check that cannot be decided within the bound
  raises `PermissionDepthExceeded`; it never answers `NO` by truncation and
  never `HAS`. A queryset scope and `accessible()` include only what is
  provable within the bound and do not raise. A closure over stored tuples, a
  backed path or nested groups that converges within the bound is exact, data
  cycles included. A row with more than `REBAC_DEPTH_LIMIT` ancestors on a
  self foreign key, which includes every row on a cycle of that column, is
  granted when an ancestor within the bound grants it; otherwise a point
  check on it raises.
- **`rebac.E016` has a different rule.** A recursive component is refused
  when a permission of the component is reached through the right-hand side
  of `-` inside the component (`read = viewer - parent->read`), or when one
  expression uses permissions of the component more than once
  (`read = parent->read + parent->read`). The refusal is a `SchemaError`
  whose message ends with `(rebac.E016)`, raised when a permission is
  evaluated and when a policy write would publish the component.
  Intersection with, and exclusion of, something outside the component is
  accepted, so `read = (viewer + parent->read) - banned` compiles, and so
  does a `tighten` override on a recursive permission; 0.23.0 to 0.24.2
  refused both.
- **Writes are not serialized on one lock.** The per-alias lock that every
  index-affecting write took is gone. A queryset write to a column the
  policy reads selects the statement's primary keys, gates those rows from
  their stored values (read under a row lock inside the write's transaction)
  and writes exactly those rows by key: a row that starts matching the filter
  in between is neither gated nor written. A grant revoked concurrently is
  not serialized with a write that was authorized before the revocation
  committed.

### Removed

- `manage.py rebac index rebuild` and `manage.py rebac index verify`.
- System checks `rebac.E013` (index readiness), `rebac.E017` and
  `rebac.E019`.
- Settings `REBAC_INDEX_LOOKUP_LIMIT` and `REBAC_INDEX_CONDITION_LIMIT`.
  Nothing caps the number of distinct caveat instances a read decides.
- The tables of `IndexTerm`, `IndexEdge`, `IndexMember`, `IndexCover`,
  `IndexWork` and `IndexState`, and the columns
  `SchemaGeneration.index_revision` and `index_program` (migration `0009`).
- The packages `rebac.index` and `rebac.models.index`. Three modules moved:
  `rebac.index.codec` is `rebac.codec`, `rebac.index.time` is `rebac.clock`,
  and `rebac.index.program.program_errors` is
  `rebac.compile.program.program_errors(schema)`.
- The error log and runtime warning for an autocommit save of a third-party
  tracked model. There is no maintenance for such a save to leave behind.

### Added

- `rebac.compile`: the permission compiler (`program`, `predicate`,
  `conditions`, `formulas`, `read`, `evaluate`), and `rebac.watch`: the map
  of the columns a policy reads (`watched_for`, `gate_policy`, `model_write`).
- `caveat_key` on `Relationship` and `RelationshipRegistry`: a digest of the
  caveat name and pinned context, written with the tuple by instance saves,
  raw fixture saves, `write_relationships()` and `bulk_create()`. Migration
  `0008` adds the column and fills it for existing rows, 1,000 per batch.
- Migration `0009` drops the index tables and columns and creates the
  `SchemaGeneration` row (`pk=1`) when it is absent.
- Migration `0010` gives `caveat_key` a database default, so a writer that
  does not know the column (a historical model at an earlier migration state,
  a raw insert) can still insert a relationship row.

### Changed

- Policy writes (schema rows, overrides, `rebac sync`,
  `rebac.schema_changes()`) serialize on the `SchemaGeneration` row and
  validate the composed policy once, when the outermost owner exits.
- An unresolvable backing raises `SchemaError` citing `rebac.E009` from the
  reads whose permission reaches it. Permissions that do not reach it are
  still decided.
- `rebac.E014` reads "identity cannot be compared with stored tuples".
  `rebac.E015`: models a permission reads must share the relationship
  database alias. `rebac.E018`: a model on a backing path needs a write
  owner so that writes to it are gated.
- `rebac.testing.install_schema(schema, backend=None, using=None)` installs
  a manual schema and makes sure the generation row exists. It rebuilds
  nothing.
- `RebacTrackedMixin`, `TrackedQuerySet`, `TrackedManager` and
  `REBAC_TRACKED_MODELS` keep their names. They own gated writes; they
  maintain nothing.
- Membership in stored sets (nested groups, role membership held in tuples)
  is decided before the statement: the operation follows the tuple table
  from the actor until no new set appears, one statement per level of
  nesting, and binds the sets as id lists. It is exact at any nesting depth,
  data cycles included, and a statement that authorizes re-reads the
  decision in its own snapshot. An evaluator scope keeps the decision until a
  tuple is written in the process. A set that admits a column-backed set, and
  an actor in more than 256 sets, keep the membership inside the statement.
- A scope decides the small sets of rows behind its arrows first (the
  folders a file's scope reaches, the messages a part's scope reaches) and
  binds them as key lists, up to 5,000 rows a statement; a hierarchy over a
  self foreign key is followed from its seeds, level by level. The scope
  statement re-reads every decided set in its own snapshot and at its own
  instant. Sets that do not fit stay inline.
- A point check looks its one object up by key instead of building the set of
  every qualifying row.
- A caveated read decides the distinct caveat instances of the relations in
  its reach in Python, from one query, and binds the decided keys into the
  statement. A permission with no caveated relation in reach runs no such
  query.
- Test modules: `tests/test_index_*.py` are replaced by
  `tests/test_compile_*.py`, `tests/test_read_contract.py`,
  `tests/test_write_effects.py`, `tests/test_write_propagation*.py`,
  `tests/test_watch.py`, `tests/test_codec.py`, `tests/test_policy_checks.py`
  and `tests/test_reference_model.py`. The markers `index_exhaustive` and
  `index_shard` are `reference_exhaustive` and `reference_shard`.
  `make test-index-reference` is `make test-reference`; `make test-index`,
  `make test-index-postgres`, `make test-scale` and
  `make test-scale-postgres` are removed. There is no scale suite at the
  moment.

### Added (bulk checks)

- `Backend.check_bulk_permissions(items)` and `rebac.CheckItem`, after
  SpiceDB's `CheckBulkPermissions`: one `CheckResult` per item, the answers
  of `check_access()`. `LocalBackend` decides the stored sets of the actors
  together and the bounds of up to 50 items by one statement (cut at about
  64 KB of text), so asking
  which of many users hold a permission on one resource no longer costs
  statements per user. Any other backend gets the item-by-item default.

### Fixed

- A `values()` / `values_list()` projection that names only computed values
  (annotations) is no longer refused as if it projected every gated field.
  The guard still refuses a computed value whose expression reads a gated
  column.
- The projection guard reads every operand of a `union()`,
  `intersection()` or `difference()`, as Django will select from it. It read
  only the first, so a gated field projected by a later operand was returned
  unredacted.
- A combination that returns model instances is refused under field read
  enforcement unless every operand loads every field of the one model,
  without `only()`, `defer()` or `select_related()`, when a model involved
  has a gated field or `select_related()` is used. An operand's rows become
  instances of the first operand's model column by column, which put a gated
  value into a field that nothing redacts. Combine `values()` projections
  instead.
- A gated field of a joined model is refused in a projection
  (`values("folder__name")`, `annotate(n=F("folder__name"))`), like one of
  the queryset's own model. It was returned.
- Selected SQL written by hand (`extra(select=...)`, a `RawSQL` annotation,
  a function with a caller-supplied template) is refused under an actor when
  field read enforcement is on, on any model, for model instances as for
  projections: it can read any column, so no field gate can be checked.
  It was returned as written. Read it under `sudo(reason=...)`, or name the
  columns through ORM expressions.
- A check whose actor's stored sets were changed by another process during
  an evaluator scope answers from current data. It raised
  `PermissionDepthExceeded` when a recursion was in reach of the permission.
- `Meta.rebac_resource_type` and the other `rebac_*` options are on
  `_meta` when Django sends `class_prepared`. They were stored after the
  class was built, so a receiver of that signal saw a model without them.

### Unchanged

- Every authorization rule: the resource `write` / `create` / `delete`
  gates, field gates, invariant 5d and its entry points. The strict expected
  failures for proposals 0011 and 0013 stay pinned.
- The three-state `CheckResult`, `.zed` schemas and directives, relationship
  storage in both shapes, and every name exported by `rebac`.
- The statement clock is the application's (`django.utils.timezone.now()`),
  bound as one parameter per statement.

### Upgrade

- Apply the migrations: `manage.py migrate`. `0008` passes every
  relationship row through the ORM once; `0009` drops the index tables. No
  command is needed afterwards.
- Remove `rebac index rebuild` and `rebac index verify` from deploy scripts,
  and any CI or periodic step that verified the index.
- Remove `REBAC_INDEX_LOOKUP_LIMIT` and `REBAC_INDEX_CONDITION_LIMIT` from
  settings, and `rebac.E013`, `rebac.E017` and `rebac.E019` from
  `SILENCED_SYSTEM_CHECKS`.
- Change `from rebac.index.program import program_errors` to
  `from rebac.compile.program import program_errors`; it takes the parsed
  schema alone. Change imports of `rebac.index.codec` and `rebac.index.time`
  to `rebac.codec` and `rebac.clock`.
- Choose `REBAC_DEPTH_LIMIT` to cover the deepest recursive chain in the
  data (folder trees, nested groups, role inclusion). A chain deeper than the
  limit is silently absent from scopes and raises on point checks. Each level
  adds SQL to every statement that reads the recursive permission; SQLite
  refuses the tuple- and path-backed recursive statements of the test schema
  at a limit of about 20.
- Run `manage.py check --database <alias>`: `rebac.E016` reports a stored
  policy the compiler refuses.

### Not verified

- Permissions that recurse through each other (`folder#view` through
  `project#access` and back) are unrolled to the depth bound without a
  convergence test: over a data cycle a check that is not granted raises
  `PermissionDepthExceeded`. Pinned as an expected failure.
- PostgreSQL behaviour at a consumer's scale (15.7 million rows) is being
  trialled. This entry makes no claim about query plans at that size.
- Tier 3 (`make test-release`) was not run.

## [0.24.2] — 2026-10-01

### Changed

- The identity conversion's guard (`codec.to_wire()` / `to_column()`) is
  compiled by Django once per identity field, direction and connection, and
  reused: each use compiles only its own expression. The guard was rebuilt and
  recompiled at every use, 186 times for one model save in the maintenance
  test schema. A save there went from 110–120 ms to 50–60 ms on SQLite with
  the same 102 statements; scoped reads use the same conversion. The SQL and
  parameters are unchanged, pinned by `tests/test_index_codec_cache.py` on
  SQLite and PostgreSQL. This is the first part of proposal 0014 step 1.
- Permission-index maintenance now compares projected edges and derives grant
  nodes stratum by stratum only where an edge or input row changed. Membership
  removals clear the former container closure before deriving it; additions
  propagate in waves. Arrow via-edge changes seed their readers even when the
  via relation stores no grant rows, and recursive strata address only their
  exact type/node pairs. Grants continue to hold sets by reference. The
  existing global lock, nested Zookie behavior and large-batch rebuild remain.
- Focused SQLite cost cases, measured on this change against 0.24.1. Each cell
  is deleted / inserted / Python rows / SQL statements for one maintenance pass;
  deleted and inserted count actual index writes, including unchanged grant or
  membership rows still rewritten inside a reached stratum.

  | Case | 0.24.1 | New pass |
  |---|---:|---:|
  | Own-object grant | 0 / 3 / 21 / 73 | 0 / 3 / 24 / 78 |
  | Identical source projection, 12 arrow dependents | 39 / 39 / 172 / 119 | 0 / 0 / 21 / 64 |
  | Changed follower node, 20 arrows reading unchanged read node | 63 / 66 / 277 / 123 | 0 / 3 / 32 / 87 |
  | Recursive revocation through three roles and a document | 12 / 6 / 61 / 152 | 6 / 0 / 24 / 112 |
  | Set-membership revocation | 7 / 4 / 27 / 101 | 6 / 3 / 25 / 85 |
  | Expiry payload update through an arrow | 6 / 6 / 42 / 118 | 3 / 3 / 34 / 101 |
  | Condition payload update through an arrow | 6 / 6 / 40 / 116 | 4 / 4 / 32 / 100 |

  SQL statement counts increased from the first 0009 implementation in six of
  these seven cases (by 3 to 12 statements) because each stratum now reads and
  clears its exact type/node rows and checks direct edge inputs. The
  membership-removal branch deliberately recomputes the former container
  closure, as 0.24.1 did, to remove grants sustained by a cycle.

### Fixed

- A stale grant in 0.24.1: an arrow whose via relation is used only as a
  subject set (so it stores no grant rows) did not see that relation's edge
  changes, and a revoke through it left the arrow's grant in the index. The
  change-propagating maintenance above seeds arrows from the via relation's
  edges directly.
- A `RebacMixin` or `RebacTrackedMixin` model keeps the base manager it
  declares. Since 0.23.0 the metaclass set `base_manager_name = "_rebac_base"`
  on every model, so a declared `Meta.base_manager_name` was discarded without
  an error and the model's own base-manager methods and write policy were
  gone from `Model._base_manager`. The declaration is now honoured from the
  model's own `Meta` or from any parent model, read in base order (Django's
  own fallback reads only the first parent, which would be the library mixin).
  `_rebac_base` is injected only when nothing is declared;
  `base_manager_name = "_rebac_base"` opts back into it.
- A `RebacMixin` or `RebacTrackedMixin` model with no `Meta` of its own takes
  its parent's Django options again (`ordering`, `indexes`, `constraints`,
  `permissions`, verbose names, `default_manager_name`). Since 0.23.0 the
  metaclass handed Django a `Meta` holding only the two manager names, so
  Django never looked at the parent's and the options were dropped without an
  error. The `rebac_*` options are unchanged: they pass to a child only
  through a `Meta` the child writes, as before 0.23.0.
- `exclude()` across a to-many relation works on a scoped queryset
  (`Model.objects.with_actor(a).exclude(children__field=value)`, reverse
  foreign keys and many-to-many alike). Django builds the `NOT EXISTS` for
  such an exclude from the outer query's class; since 0.22.0 the library
  treated that inner query as an embedded queryset and scoped it, which
  raised `MissingActorError` without an ambient actor and compiled invalid
  SQL (two tables, no join) with one. It is now left as the correlated piece
  of the outer statement it is. A queryset passed inside the exclude keeps
  its own scope.

### Added

- `rebac.TrackedQuerySet` and `rebac.TrackedManager` are public: the unscoped
  queryset and manager whose writes maintain the permission index. A declared
  base manager must be built over a `TrackedQuerySet` subclass, for example
  `models.Manager.from_queryset(MyTrackedQuerySet)()`. Class creation raises
  `ImproperlyConfigured` for any other queryset, including the scoped
  `RebacQuerySet`.
- System check `rebac.E023`: a declared base manager whose `get_queryset()`
  returns another queryset class, or filters rows. The library reads source
  rows through the base manager, so it must return every row.
- `rebac.testing.install_schema(schema, *, backend=None, using=None)` makes a
  `LocalBackend` with a manual schema the active backend and rebuilds the
  index to match the stored rows. It replaces writing the private
  `rebac.backends._backend` in a dependent project's tests.
- `rebac.schema_changes(using=None)`: a context manager that groups writes to
  stored schema rows (definitions, relations, permissions, overrides) into one
  maintenance pass, so the index is rebuilt once when the block exits. Outside
  it each schema-row write rebuilds the affected types and their dependents on
  its own: deleting thirteen relations of a type one by one walked that type's
  rows thirteen times. The block is one transaction and holds the index lock;
  change the schema before writing relationships inside it.

### Migration notes

- A model that already declared `Meta.base_manager_name` gets a migration:
  its recorded `base_manager_name` changes from `_rebac_base` to the declared
  name. Run `makemigrations`.
- Such a model now fails at import if its base manager's queryset is not a
  `TrackedQuerySet`. Derive the queryset from `rebac.TrackedQuerySet`.
- A model with no `Meta` of its own whose abstract parent declares options
  gets a migration restoring them (`AlterModelOptions`, `AddIndex`,
  `AddConstraint`). Run `makemigrations` and read it before applying: a
  restored unique or check constraint fails if rows written under 0.23.0 to
  0.24.1 violate it.


## [0.24.1] — 2026-10-01

### Fixed

- The projection guard attributes a column to a queryset's projection only
  when it is read from that queryset's own row. A column read inside a nested
  query under the nested query's aliases is decided by that query's own scope:
  a bypass subquery may read it, and an actor-scoped subquery answers for its
  own projection when it is resolved. 0.24.0 attributed a nested alias's column
  to the outer projection by field identity, so an `Exists` or `Subquery` over
  a bypass queryset of the same model that read a gated column raised
  "Cannot project gated field(s)" for every reader. A direct `F("gated")`
  annotation and an `OuterRef("gated")` read of the outer row still raise.
- A bypass queryset embedded in an expression (`Exists`, `Subquery`, a
  `pk__in=` lookup) writes its `sudo.bypass` audit row when the statement it
  was resolved into is compiled for execution, once per execution, not when
  the expression is built. 0.24.0 wrote the row at resolution, which is a
  database write during app initialisation for annotations built at import.

### Docs

- `docs/ROADMAP.md` states the 1.0 plan: integration at Django's SQL
  compilers (proposal 0013), single storage, identity as a stored column, one
  bypass primitive, overrides as AST operations, with the order of work and
  the measurements that decide it. `CLAUDE.md` is a symlink to `AGENTS.md`.

## [0.24.0] — 2026-10-01

### Breaking

- In 0.24.0, `grant_subject_ref` emits a 46-character `v2_` SHA-256 based ID over
  length-prefixed principal and agent types and IDs. Migrate grant objects and
  relationship tuples together; neither older dot-joined IDs nor `v2.` IDs match.
- M2M writes need an actor and `write` on every resource endpoint whose backed
  relation changes; reverse FK saves, backing-filter column changes, signal-free
  bulk writes, and symmetrical self-M2M mirror edges follow the same rule.
  Bulk expressions whose backed values cannot be resolved, and tracked-model
  conflict updates to watched backing columns, are refused.
- Manager and queryset `raw()` require an explicit bypass; actor-scoped raw SQL
  is refused.
- Relationship queryset `update()` is unsupported. Instance saves and deletes
  now maintain the index through tuple owners.
- Pickled querysets shed pinned actor, bypass, results, and applied scope.
- CEL runtime errors raise `CaveatUnsupportedError`; stored `None` caveat
  parameters count as missing, and undeclared identifiers fail schema validation.
- Duplicate relation and permission names are rejected by schema validation.
- Override composition rejects newly introduced undefined names. Pre-existing
  baseline errors do not become new composition failures.
- MCP refuses non-canonical model IDs in `id_arg` and create relation overlays.
- `rebac.E002` fires when the configured authzed client is missing.
- Schemas using expiration have a changed deterministic content hash.
- Backed-edge writes and tracked deletes require an actor and declaring-resource
  `write` only when that resource type declares a permission literally named
  `write`; other types, including resources with `edit` or `update`, rely on
  the consumer's Django permissions pending proposal 0011. Reverse FK
  `add(bulk=True)` and direct auto-created through writes now receive this gate.
- Base-manager `update()` and `bulk_update()` of a watched column, reverse FK
  `add(bulk=True)` and collector `SET_NULL` on a backed FK raise
  `MissingActorError` in strict mode without an actor.
- An unwatched M2M on a `RebacMixin` owner still requires `write` on the owner
  row; before the first `rebac sync`, such writes need sudo.
- `Relationship.objects.bulk_create(update_conflicts=True)` raises `ValueError`
  unless the conflict target is the tuple's identity and only metadata columns
  update.
- Create-relation overlays with a malformed, non-canonical, disallowed or
  empty subject, or an undeclared relation name, refuse the preflight instead
  of resolving as an absent edge.
- A schema that declares a caveat needs the `caveats` extra (`cel-python`);
  without it `manage.py check` reports `rebac.E021`.
- Write expressions that splice literal SQL (`RawSQL`; a `Func`, `Case` or
  `Subquery` with a caller-supplied `template` or `arg_joiner`; a `Func` whose
  `function` is not an identifier; a subquery using `extra()` in its select,
  where, tables or ordering) are refused on models with field read gates when
  they appear in the written value's expression tree. A `Q` inside a `When`
  condition and an `F()` over a destination annotation are not traversed;
  pinned for proposal 0013.
- Known gaps pinned as strict expected failures for proposal 0013
  (`tests/test_security_proposal_0013.py`): a hand-built `Case` on a watched
  column whose leading arm SQL evaluates before the literal `When(pk=...)`
  arms; literal SQL behind a `Q` or a destination annotation; a related-manager
  call from a multi-table child of the declaring model; queryset writes
  through an auto-created through model's `_base_manager`; a `RebacMixin`
  base-manager `update()` of a watched scalar column.
- The D2 autocommit warning is emitted for tracked `auth.User` and `auth.Group`
  writes again, including `createsuperuser`.
- Stored overrides whose names no longer resolve against the baseline are
  ignored with `rebac.W010`; narrowing overrides are therefore dropped whole
  until proposal 0012 lands.
- Direct `Relationship.objects.bulk_create()`, including conflict updates,
  participates in tuple ownership and index maintenance; a batch of 500 or
  more tuples rebuilds the index in full inside the owner rather than
  deriving incrementally.

### Fixed

- M2M owner writes retain their `write` gate when the through table backs no
  relation; watched through captures now follow changed FK pairs and avoid
  duplicate related-manager gates. Through-source capture resolves the owner
  before the M2M hop, so direct bulk inserts retain edges when source and
  target primary keys differ.
- Relationship conflict upserts cannot move tuple identity through a primary
  key conflict; metadata-only upserts retain index maintenance in both stores.
- Create overlays reject malformed and disallowed subjects and unknown relation
  names before permission evaluation, including MCP create arguments.
- CEL validation rejects leading-dot identifiers, invalid macro binders and
  `reduce`; undeclared caller keys never enter evaluation. Missing cel-python
  reports `rebac.E021` only when a caveat schema is installed.
- PostgreSQL `Cast(Case(...))` bulk updates pass the backed-field gate when
  authorized; `RawSQL` writes on field-gated models are refused.
- Escaped `scoped()` bypasses receive their own audit row, CEL exception
  contexts redact caller values, and FK attname updates use the backed gate.
- Tracked models with a callable field named `actor` use ambient scope; M2M
  `set(objs=...)` passes its keyword argument through the checked wrapper.
- D2 autocommit warnings again include tracked auth users and groups. The
  autocommit drift itself remains with proposal 0012.
- Slow four-hop test fixtures write their gated backing field under sudo.
- Backend relationship batches use one tuple owner without per-row savepoints
  while retaining model signals; backed-row bulk gates batch watched FK and
  reverse-source lookups.
- Field-read write-expression checks include concrete parent columns on
  multi-table-inheritance resources.
- Middleware grants the superuser request bypass only when the resolved actor
  is the active session superuser's own subject.
- DRF denies unresolved identities on REBAC objects; unrelated objects retain
  the adapter's pass-through behavior after actor and action admission.
- MCP and create preflight refuse caller-supplied empty resource or overlay
  subject IDs, keeping the backend's internal model-level sentinel private.
- Create overlays validate every model-backed subject against its identity
  codec, including MCP relations and subject-set candidates.
- Backed M2M and FK writes check both affected resource endpoints, batch the
  gate, and audit denials.
- `QuerySet.explain()` describes an actor-scoped query.
- Relationship instance saves/deletes and queryset deletes maintain the
  permission index; backend-owned deletes capture tuples once.
- Refreshing a redacted model instance leaves previously denied fields hidden.
- Bulk updates and instance saves check read gates on source columns used by
  `F()` and other ORM write expressions, and refuse subqueries over models
  with gated fields.
- Bulk denial messages reveal neither resource IDs nor unreadable row counts.
- CEL runtime errors redact caller values while retaining parameter names.
- Superuser middleware suppresses bypass when user identity resolution fails.
- Every public queryset, instance, and block bypass emits one `sudo.bypass`
  audit row when used. Engine-internal captures do not. Audit durability follows
  the enclosing transaction.
- Module permission checks use effective index grants for each model's default
  action, including group and wildcard paths.
- Nested relationship writes derive index effects before returning a Zookie;
  outer tokens cover nested xids and ambient tokens never regress.
- Nested tuple derivation preserves the outer owner's old-state work and defers
  vacuum and schema rebuild until that owner exits. Consumer Relationship
  signal writes receive their own tuple ownership instead of inheriting an
  ambient engine exemption.
- Non-canonical model-backed create-overlay subjects refuse the whole preflight;
  schema-owned constant targets retain their declared wire spelling.
- OuterRef reads of destination fields in subqueries obey field-read gates.
- Tracked deletes, reverse FK bulk adds and direct through writes check affected
  backed resources; authorized literal `bulk_update` Case values proceed.
- Backed-edge denial audit rows survive owner rollback and name the declaring
  resource. M2M related managers preflight outside Django's internal atomic.
- Unwatched M2M writes under sudo before the first sync do not load a program.
- The related-manager wrapper exempts only the pairs it gated from the
  per-row gates; through rows written by consumer `m2m_changed` handlers during
  the call are gated.
- Caller-supplied subjects for a filtered const-backed relation must be the
  constant's own target; an unfiltered constant still refuses any supplied
  tuple.
- Each `bulk_update` statement freezes the rows it writes under a
  per-statement work tag, so a multi-batch authorized update passes and no
  primary-key list travels through SQL parameters; a `Case` with an arm whose
  condition is not a plain `pk=<literal>`, an expression result or a default
  is refused by the shape check (see the pinned gaps above for the arms that
  evade it).
- A symmetrical self-M2M gates its through pairs once; a multi-table child's
  related-manager call no longer crashes but is not gated (pinned).
- Restored evaluated querysets redo field redaction and prefetch after unpickling.
- CEL schema validation uses cel-python's syntax tree, accepting macro variables,
  hexadecimal and exponent literals, type constants and raw strings. Coercion
  errors and chained causes redact caller context values.
- Explicit queryset sudo on `raw()` emits one audit row; `scoped()` under an
  ambient sudo block does not emit a second row.
- Stale stored overrides that reference removed baseline names are ignored and
  reported by `rebac.W010` instead of breaking permission reads.
- Queryset pickling no longer executes the query before dropping its results.
- DRF denies declared non-model REBAC objects with missing or empty IDs.
- Django async permission checks reach `RebacBackend` through `ahas_perm` and
  `ahas_module_perms`.
- The schema tokenizer accepts CEL division, modulo, and single-quoted string
  literals in caveat bodies.
- Backend configuration checks report invalid selection, missing SpiceDB
  settings or client, and authenticate backend identity without crashing.
- Admin autodiscovery imports `rebac.admin` without a runtime generic shim.
- `build-zed` emits `use expiration` when required.
- `rebac explain` prints the composed effective permission expression.

### Tests

- The test commands follow the three tiers of ARCHITECTURE.md § Test tiers.
  `make check` (tier 1) runs lint, format, mypy and pyright, then the SQLite
  suite in parallel with work stealing, stopping at the first failure.
  `make test-pg` (tier 2) runs the tests marked `postgresql` or `pg_delta` on
  PostgreSQL. `make test-release` (tier 3) runs `slow` on SQLite, the whole
  suite on PostgreSQL, the scale budgets on both vendors, the reference sweep,
  the vendor contracts and a random-order run in sequence; it continues past a
  failing part and reports each one. `make test-parallel` is removed.
- The default per-test timeout is 10 s instead of 300 s. The targets that
  select `slow`, `scale`, `index_exhaustive` or `schema_vendors` pass
  `--timeout=300`.
- `make pg-up` starts a disposable `postgres:16` container on a
  Docker-assigned port and prints the `REBAC_TEST_POSTGRES_URL` to export;
  `make pg-down` removes it. The PostgreSQL and vendor targets fail naming a
  missing URL, driver or Docker instead of skipping.
- CI runs tier 1 (`test (3.14, 6.0)`) and tier 2 (`postgres-delta`) as two
  parallel jobs; the scale budgets moved out of CI. The PostgreSQL workflow is
  replaced by Release, which runs tier 3 nightly on `main` and on demand, one
  job per part, with the reference sweep split across six jobs by expression
  shape.
- Publish to PyPI reads the result of the `test (3.14, 6.0)` job instead of
  the conclusion of the whole CI run, so a tag publishes on tier 1 alone and a
  `postgres-delta` failure does not hold it back.

## [0.23.2] — 2026-09-30

### Fixed

- A model write re-derived every resource that shared its target: creating a
  post re-derived every post in its folder, so a seed that writes through the
  owners slowed down quadratically. The written row's field-backed targets no
  longer enter the maintenance region; an edge belongs to its source.
- The arrow rule's type-level lane joined type-level rows through a synthetic
  `$type` edge per object; on fresh PostgreSQL tables the planner could pick
  nested loops over that join and a rebuild ran for minutes. Each type-level
  row is now applied with one indexed query over the arrow's edges, and the
  `$type` edges are gone. The vacuum keeps the object terms of defined types,
  which those edges used to keep.
- When the index build cannot resolve a backed relation, its error carries the
  reason that `rebac.E009` reports (for example, which resource or subject type
  has no concrete Django model) instead of only the relation's name.

### Tests

- CI runs on `main`, version tags and pull requests, not on every branch push,
  so a commit pushed to a lane and to `main` is tested once. The PostgreSQL
  workflow runs the suite and the scale budgets as two independent jobs.

### Documentation

- The scope-plan cache's exception to the ORM-only rule is permanent, with the
  measurements in ARCHITECTURE.md: every public-API alternative costs 17–19 ms
  per scope for an eleven-lookup plan against about 1 ms, because Django
  re-resolves an embedded queryset's whole expression tree on every statement.

## [0.23.1] — 2026-09-30

### Changed

- A queryset scope compiles its permission plan once per process for each
  program, node and shape of actor, instead of once per queryset. Building and
  compiling a scoped queryset went from about 35 ms to about 1 ms for a
  five-site plan on the library's benchmark; the first use of a new key still
  compiles the plan (about 27 ms). The plan is an uncorrelated subquery; the
  actor's id, the clock and the manual-schema revision are parameters, and the
  readiness fence still runs when the statement executes.
- **Exception to the ORM-only rule, until a Django-native design replaces it:**
  the cache keeps the SQL Django compiles for the plan (`Query.get_compiler()`)
  and embeds it from a custom expression.

### Tests

- CI is three workflows. **CI** runs lint, types and the parallel SQLite suite
  on every push. **PostgreSQL** runs after CI succeeds. **Publish to PyPI**
  runs after CI succeeds on a `v*` tag and no longer runs the suite again.
- CI uses uv's managed Python, whose bundled SQLite accepts deep read plans.
  SQLite 3.45 (Ubuntu 24.04's system library) refuses a nine-lookup plan with
  `parser stack overflow`; see Known limits in ARCHITECTURE.md.
- A test no longer leaves a proxy of the user model in the global app
  registry, where later system checks failed on it.

## [0.23.0] — 2026-09-30

### Added

- A derived LocalBackend permission index shared by both relationship storage
  modes. Six tables store interned terms, projected edges, userset membership,
  monotone grants, maintenance work and the per-alias lock. A grant can hold a
  named intersection or subtraction site by reference. Reads evaluate that
  site from indexed sets when the query runs.
- `rebac index rebuild` and `rebac index verify`, with `--database` and
  repeatable `--type` selection. Verify compares full payloads in a
  rolled-back rebuild. Sync builds an unready index even when schema text
  has not changed.
- Checks E013 (readiness), E014 (identity codec), E015 (cross-alias backing),
  E016 (site on a recursive cycle), E017 (condition limit), E018 (untracked
  backing model) and E019 (static read-plan limit). E016 and E019 also run
  when a schema row or an override is written, `sync` included: a refused
  program raises `SchemaError` and rolls the write back.
- `SchemaGeneration.index_program` records the program that derived the
  index. Every read statement requires it to be the program the statement was
  compiled with, so a queryset built before a policy change returns no rows
  after it. An index derived by another program, as after an upgrade that
  changes derivation, reports E013 until `sync` or `rebac index rebuild`.
- `REBAC_INDEX_CONDITION_LIMIT=256` bounds caveat contributions and
  `REBAC_INDEX_LOOKUP_LIMIT=64` bounds the number of lookups in a permission
  read plan. E019 reports an oversized plan during checks.
- Differential and finite-domain reference suites, structural read-plan and
  scale tests, PostgreSQL CI, and an opt-in MySQL vendor suite.

### Changed

- Every persisted permission read uses the same index compiler, including
  queryset scopes, checks, `accessible`, `lookup_subjects`, field gates
  and bulk guards. The SQL shape depends on the static schema plan, not on
  graph depth or number of users. Positive data cycles terminate at a
  fixpoint. `REBAC_DEPTH_LIMIT` bounds only the `check_new` walker.
- The index stores monotone sets; named set sites evaluate `&` and `-` at
  read time. A site is evaluated at the object being checked, or at the holder
  of the row that holds it: an arrow or constant target. Sites are named by
  content, so a name keeps its meaning when an override is added or removed.
  Rebuild derives each rule with a set-based queryset. Site read size grows
  linearly with its plan; E019 bounds it. An arrow into a node with type-level
  rows materializes one row per edge.
- A grant holds a set by reference: a membership write never rewrites the
  grants of the set's consumers. A relation has grant rows when a permission
  names it, an arrow targets it or a site takes it as an operand, and a write
  to it derives those again. Maintenance follows what derivation reads, not
  holders, and a change at a type-level scope no longer derives every object
  of the type again.
- A caveat that its pinned context decides is decided at derivation, unless an
  override can redefine it. Scopes and `accessible()` list such rows.
- A maintenance pass reads and derives only the resource types its region
  contains. It reads no whole source, model or index table, so one write costs
  the same whatever the size of the index and of the schema.
- The index reads the rows of a resource model only when Django manages its
  table. An unmanaged model can be the anchor of a type whose objects exist
  only in relationships and have no table; its objects are the ones that
  relationships, constants and backings name. `resolve_subjects()` omits them.
- Before the first `sync` on an alias there is no index to maintain: a source
  write proceeds without a pass and reads stay closed. The same holds while
  migrations run and the library's tables are missing or lack a column.
- Extend/loosen override arms carry their deadlines into derived expiry.
  Disable/tighten sites become identities when their deadlines pass;
  recaveat selects the caveat definition at read time. Time passing does
  not require index maintenance.
- `lookup_subjects()` expands arrows and nested usersets completely. It
  lists the subjects a stored row or membership names on a path to the
  permission. `authenticated` and `anonymous` name nobody, as before; a stored
  wildcard is listed as `type:*`. Enumeration returns only definite results.
- A check that a caveat can reach reads its rows in one statement and keeps
  the three states. **Changed:** a conditional result now reports the
  parameters it still needs, whatever the order of arms and tuples. The
  walker also reported the parameters of paths that cannot hold and of
  alternatives made unnecessary by one that holds; those are no longer
  reported. The set is always within the one 0.22 reported.
- A read with `context` names the caveats the context decides to its statement
  in one parameter; the statement does not grow with their number.
- Source and index writes share one transaction and a global lock per
  database alias. Explicit-sender lifecycle receivers preserve Django's
  fast delete and unrelated M2M fast-add paths. RebacMixin gates create
  and update in `save_base` before consumer `pre_save`; move preparation
  into `save()` or `proposed_relationships`.
- Added `RebacTrackedMixin` and `REBAC_TRACKED_MODELS` for backing models.
  Third-party tracked model saves require `atomic()` or `ATOMIC_REQUESTS`.
  In autocommit the receiver warns after the source write, then maintains
  the index. Unsupported raw and signal-free writes require rebuild.
- Override owners audit bulk create and delete. Only ContentType cascades
  need override lifecycle receivers. Index foreign keys to terms use
  `DO_NOTHING` with database constraints, and dependency-ordered public
  `QuerySet.delete()` clears internal rows.
- Migration `0007` creates the index and seeds its lock row. Reads fail
  closed until sync or rebuild publishes the matching schema revision.

### Limits

- E016 rejects `&` and `-` sites on recursive cycles, including self-loops.
  This is a deliberate LocalBackend divergence in 0.23.0. **Changed:** it
  applies to overrides too. A `disable` or `tighten` on a recursive
  permission, which 0.22 evaluated per object, is refused when written.
- The index has no depth limit: where the walker raised
  `PermissionDepthExceeded`, a read now terminates and answers.
- Broad graph fan-out and the per-alias global lock can make maintenance
  expensive. MySQL 8 vendor testing remains a release gate.

## [0.22.1] — 2026-09-29

### Fixed

- Local scope intersections and exclusions compile independent primary-key
  membership sets instead of multiplying their disjunctive paths. SQL grows
  additively, shared intersection arms emit once, and exclusions retain NULL-safe
  semantics. Recursive dispatch paths still flatten inside each operand so the
  recursion bound widens those paths without deepening their SELECT nesting.
  The depth-12 binding regression shrinks from 1.89/2.63 MB to 74/101 KB in
  denormalized/registry storage, with check/scope parity on SQLite and PostgreSQL.
- The recursive frontier probe retains its 0.22.0 placement in `as_sql`, now
  over the additive candidate form. Candidates stream in batches of 256 through
  the bounded walker; `PermissionDepthExceeded`, boolean early returns and
  **RG-01** enumeration/bulk behavior are preserved. Django's compiler and
  operations classes are not modified. **RG-03** (conservative correlated scope)
  and **RG-04** (probes at each compilation, including SQL rendering) remain open.
  Converted tuple IDs likewise retain their compile-time resolution and observe
  pending-scope revocations.

### Tests

- Add pytest-xdist and opt-in pytest-randomly to the development extra, with
  `make test-parallel` and CI using `-n auto --dist loadfile`. Serial `make test`
  and `make check` retain their ordering; random ordering uses
  `-p randomly --randomly-seed=137`.
- Isolate registrations, backend/schema caches, process memos and actor contexts
  between tests. Pytest-django owns per-worker databases, temporary files remain
  worker-local, and disposable vendor containers use worker/PID names and dynamic
  host ports. Add additive-SQL, exclusion, shared-arm and permission-parity
  regressions in both relationship stores, including PostgreSQL frontier-probe
  size and timing measurements.

## [0.22.0] — 2026-09-29

### Added

- Per-operation compiled SQL scope plans in `PermissionEvaluator`, shared by
  repeated querysets, filters, aggregates and prefetches. Standalone ID queries
  stay outside caller clone and alias-relabel traversal. The existing evaluator
  and `SchemaScope` own their bounded lifetime and invalidation after writes,
  transaction boundaries, rollback, schema expiry and subscription teardown.
- Reproducible PostgreSQL SQL-size and `EXPLAIN (ANALYZE)` measurements with JIT
  disabled in `python -m tests.probe_scope_plans`.

### Changed

- Local scopes use subject-first `IN` sets for stored relations, usersets and
  live field/path membership. The flat compiler deduplicates disjunctive arms
  and shares equal sources/common conditions. Both relationship stores retain
  the same permission semantics; relationship storage and schema syntax are unchanged.
- Compiled plans retain SQL only. Relationship expiration, converted resource
  IDs and recursive frontier validation remain live at SQL compilation.
  Calls outside an evaluator scope continue to compile directly.

### Fixed

- **RG-02:** bare actor-scoped querysets remain scoped in `Subquery`, `Exists`,
  `__in` and explicit `Prefetch` querysets. Queryset and SQL Query expression
  resolution fail closed without an actor; `.scoped()` is no longer required
  at these embedding boundaries.
- **RG-01:** recursive `accessible()` enumeration and bulk write guards use the
  per-resource walker for candidate rows, including denied overflow candidates,
  raising `PermissionDepthExceeded` at the same reachable bound as checks.

### Removed

- Database schema-revision triggers and their PostgreSQL function, and system
  check `rebac.E012`. Business consistency now belongs to Django schema models
  and querysets through one transactional revision owner, including bulk writes,
  relation writes and cascades. Migration 0006 removes the installed database
  objects and keeps the revision row. Raw SQL policy writes are unsupported;
  conflict-handling bulk creates are refused. Missing witness rows still disable
  caching, and `rebac sync` always publishes a new revision.

### Known gaps

- **RG-03:** correlated frontier validation conservatively covers the whole
  resource type when outer references cannot be evaluated independently.
- **RG-04:** frontier probes still run at each SQL compilation; their results
  are deliberately not cached. Recursive SQL still grows with the depth bound;
  reachability storage and structural sharing are deferred.

## [0.21.0] — 2026-09-28

0.20.0 was never published to PyPI; 0.21.0 supersedes it and includes its changes.

### Added

- Local queryset scopes compile self-recursive role-inclusion and parent arrows
  to bounded SQL in both relationship stores. Tuple hops and live field/path
  hops reuse the existing predicates, including permissions combining recursion
  with `authenticated` or filtered constants. Public signatures are unchanged.
- Recursive scopes use the existing `REBAC_DEPTH_LIMIT` dispatch frames. A
  deferred SQL boundary probe delegates potential overflow candidates to the
  check walker, preserving short-circuit behavior and `PermissionDepthExceeded`
  instead of silently truncating a long chain. Bounded graphs add one validation
  query, independent of row count. Flat join paths grow in width with the bound;
  composing role and parent recursion adds more paths. Multiple self-arrows in
  one permission are refused with `UnsupportedScope` before exponential SQL
  expansion. Non-recursive scopes retain byte-identical SQL. A recursive CTE
  seam is the eventual owner of structural sharing.
- Reproducible synced-schema SQL/parity and enumeration-versus-SQL measurements
  in `python -m tests.probe_recursive_scope`.

### Fixed

- Recursive grant and boundary SQL use flat join paths, avoiding SQLite parser
  stack and expression-depth overflow as `REBAC_DEPTH_LIMIT` increases. Registry
  joins remain inside derived sources to avoid multiplying each hop's table count.
  Acyclic scopes retain their existing SQL.
- PyPI publishing verifies the installed `rebac.__version__` after `uv sync`,
  preserving agreement with the release tag and `pyproject.toml` when the version
  comes from package metadata.
- Recursive field/attribute arrow checks retain per-resource traversal instead
  of the enumeration shortcut, so direct checks enforce the same dispatch bound.
  Subject-set-only cycles keep the exact enumeration optimization and its
  existing depth enforcement; nested-group checks retain their prior query cost.
- Dispatch-graph analysis has one shared edge extractor. Recursive compilation
  uses immutable frame context with a construction-time depth limit. Missing
  subject-set target definitions compile to false without forcing fallback.

### Known gaps

- **RG-01 — enumeration/bulk depth parity:** `accessible()` and the bulk
  `update()` authorization guard can silently truncate recursive arrows at the
  bound where `check_access()` raises. Fixed in 0.22.0.
- **RG-02 — implicit subquery scoping (highest priority, next release):** a bare
  `with_actor()` queryset consumed by `Subquery`, `Exists`, `__in`, or `Prefetch`
  is unscoped unless `.scoped()` is called. Use explicit `.scoped()` at these
  boundaries on 0.21.0. Fixed in 0.22.0.
- **RG-03 — correlated frontier scope:** correlated `Exists(scoped())` validates
  the whole resource type. One over-deep row anywhere can raise for every
  correlated use, even when the outer query would exclude that row.
- **RG-04 — repeated frontier probes:** frontier validation re-runs at each SQL
  compilation, including `count()`, materialization and rendering `str(query)`.

## [0.20.0] — 2026-09-28

### Fixed

- LocalBackend shares parsed effective schemas and schema facts by database alias
  and revision across threads. Unscoped operations validate one revision token;
  evaluator scopes retain zero-query decision-cache hits and querysets share one
  schema snapshot across authorization steps. Public signatures and schema
  semantics are unchanged; generated headers reflect the package version.
- Transactional schema-generation triggers cover sync, admin, bulk and raw schema
  writes, with rollback-safe revision identities. Override composition reads all
  targets on the schema alias. Live field, attribute and filtered-constant rows
  continue to be evaluated on every check.
- The first witnessed load verifies triggers once per alias/process. Missing
  metadata disables shared schema and decision caching; nested reads share one
  operation-local schema. Same-process schema saves also evict shared snapshots.
  Only the latest revision per alias remains in the snapshot and facts caches.
- Schema loads retry racing revisions at most three times, then fall back to an
  uncached load without raising for retry exhaustion. Database I/O stays outside
  the process lock. Database system check `rebac.E012` verifies the revision row
  and installed triggers on the routed schema database.
- `rebac.__version__` reads installed package metadata, so generated schema
  headers correctly identify 0.20.0.

### Upgrade

- Apply `0005_schema_generation` **before serving** with 0.20.0, then run
  `manage.py check --database <schema-alias>`. The migration installs internal
  revision metadata and triggers; its reverse tolerates partially removed
  triggers. The new code on an unmigrated database loads schemas uncached rather
  than raising for the absent revision table. Malformed schemas still fail closed.
  Restart workers after repairing missing metadata to re-enable caching.
- `TRUNCATE` fires none of the schema DML triggers. Run `rebac sync` afterwards,
  before resuming requests; every explicit sync now publishes a revision even
  when the declared schema is unchanged. `sync --check` remains read-only.
- Evaluator scopes preserve their existing in-flight snapshot contract. Commits
  from another process become visible at the next scope, explicit invalidation
  or transaction boundary; unscoped operations see them on the next check.

## [0.19.0] — 2026-09-28

### Added

- Schema: filtered `rebac:const` JSON annotations and canonical `ConstBinding.filters`, preserving bare-ID syntax and serialization.
- Runtime: matching-row checks, subject lookup, enumeration and lazy SQL scopes with live column freshness.
- Create preflight: filtered constants project through the existing candidate-relation owner; field and constant filters share typed, collated literals.
- Regression coverage: generic/reverse paths, same-row filters, MTI links, malformed identities and candidate/check/scope parity.
- Documentation: candidate rules have one architecture owner; structural examples and design-note references use generic names.

## [0.18.2] — 2026-09-22

### Fixed

- `RebacMixin.save()` skips adding-instance authorization rules for models
  without a REBAC resource type, preserving ordinary Django saves without an
  actor or sudo, including multi-table inheritance. Resource models retain
  insert-only saves and rejection of `force_update` / `update_fields` on new instances.

## [0.18.1] — 2026-09-22

### Added

- `RebacMixin.proposed_relationships(*, using=None)` lets models contribute post-save tuple
  facts to create preflight for `save()`, `create()`, `insert()` and each
  `bulk_create()` candidate. Field-backed, const-backed and unknown relation
  names are rejected; only subjects for relations referenced by `create` are
  resolved. Hooks receive the write alias and may return lazy subject iterables;
  applications must persist the promised tuples, including on bulk paths.

## [0.18.0] — 2026-09-22

### Added

- `rebac grant`, `revoke` and `relationships` management subcommands for
  membership grants, exact revocation and filtered tuple listing. Role helpers
  forward optional caveat parameters to the membership API.
- Public `rebac.roles.is_role_type` and `ROLE_TYPE_SUFFIX` share the role
  convention; `RelationshipTuple.__str__` supplies caveat-aware wire rendering
  for relationship models, audit targets and command output.
- Queryset/manager `insert(obj)` persists a prepared unsaved instance under
  queryset scope. `create(**kwargs)` delegates to it so domain factories can
  override one queryset method for both paths.

### Fixed

- Identity errors name the wrapped model instead of `SimpleLazyObject` when
  a lazy user or model wrapper is unsaved, unauthenticated or unresolvable.

### Changed

- **Breaking.** Create authorization evaluates the proposed row itself. The
  pre-save gate projects the candidate's schema-declared relations into
  `check_new` instead of checking `create` against an empty resource id, so
  owning some other row of the type no longer grants creating a new one. The
  queryset-level create guard is deleted; direct `save()`, `create()` and
  `bulk_create()` share the one candidate preflight, and `bulk_create()`
  accepts only exact instances of the queryset model.
- **Breaking.** Actor-scoped saves of a new instance are insert-only on every
  concrete table, including multi-table-inheritance parents; `force_update`
  and `update_fields` on an adding instance raise.
- `require_permission` binds declared `actor_arg` / `resource_arg` parameters
  from the call signature, positionally or by keyword, validates the names at
  decoration time, and lets an explicit actor take precedence over ambient
  sudo.
- Create preflight projects only relations that `create` depends on, including
  named-permission and arrow-source dependencies. Unfiltered single-hop FKs
  storing the target REBAC identity project without queries. Referenced
  reverse/many-valued first hops are empty; forward multi-hop paths, filtered
  relations, and non-direct identities resolve on the write alias, including
  MTI parent-declared FKs.
  Database-default/expression values and other unresolved facts use `None` in
  the `check_new` overlay; unknown arms fail closed under intersection and
  exclusion, while independent allowed union arms still grant. Configuration
  and data errors on referenced backings still raise before write; missing
  targets raise where a fetch is performed.
- The identity helpers in `rebac._id` and `model_resource_type` document
  their class-or-instance contract once at the owner and take a
  `model_or_instance` parameter; `RebacMixin` and field-visibility call
  sites pass the instance they hold. `model_can_resolve_subject` is
  documented as class-only, paired with the instance-based resolver.
- The lazy-user middleware regression bounds the request to a single query.

## [0.17.2] — 2026-09-13

### Fixed

- Resolve model resource and subject identity through instance metadata, so
  Django's lazy user and model wrappers retain the wrapped model's type, ID
  attribute and subject relation. Authenticated requests using a model-backed
  user no longer fail while resolving `AuthenticationMiddleware`'s lazy user.

### Documentation

- The 0.17.1 corrected contract also applies when upgrading from 0.16.3, not
  only from 0.17.0: 0.16.3's `rebac.roles` documentation and `imply` used the
  `includes: role#effective_member` shape that 0.17.1 rejects. The 0.17.1
  entry below now says so; the migration steps are unchanged.

## [0.17.1] — 2026-09-13

### Fixed

- Model identity resolution rejects `None` and empty strings before they can
  become shared invalid graph IDs. Valid zero-valued and UUID identities keep
  their existing wire representation.
- Unrelated Django model deletions skip subject resolution and relationship
  cleanup. Resource, User, Group and registered-subject cleanup retains the
  canonical identity resolver and deletion database alias.
- Repair the virtual-identity test fixture so Django initialization cannot
  shadow its computed value; the virtual live-backing regression suite now
  runs.
- The revocation regression keeps surviving direct grants in its expected
  scope instead of asserting they disappear.
- Live backing accepts ORM-queryable scalar virtual identities, including
  public IDs encoded from an existing integer primary key. Django fields own
  lookup preparation and result conversion; graph IDs and stored tuples keep
  their existing identity. Missing, model-object and non-queryable identity
  attributes remain invalid.
- Accept scalar `pk` identities on multi-table children and explicit relation
  ID attributes such as `parent_ptr_id`. Django's parent-link primary keys
  retain their native scalar conversion; relation descriptors that return
  model objects remain invalid.
- Preserve the native column optimization for unfiltered forward FK/O2O
  relations. Filtered, reverse and M2M paths correlate source rows by their
  primary key, without casting encoded public IDs. A foreign key targeting a
  different field from the REBAC identity resolves through the target model.
- Schema-dependent system checks defer unreadable persisted data while REBAC
  migrations are pending, so the ordinary migration command can apply
  `0004_field_backing_path`. Runtime evaluation remains strict, and the
  released migration is unchanged.
- Relationship cleanup covers configured Django User and Group subjects as
  well as model resources, using the deletion database alias in both storage
  modes. Unrelated identities and grants remain intact.

### Documentation

- Clarify that consumer schemas own agent delegation: the engine builds the
  grant subject but neither impersonates the grant's owner nor derives
  permissions from an agent's identity. `README.md`, `docs/ARCHITECTURE.md`,
  `docs/ZED.md` and both contributor guides now state the same contract.
- State the contributor CI matrix once: Python 3.14 × Django 6.0 × SQLite as
  declared in `pyproject.toml` and the CI workflow. `docs/ARCHITECTURE.md`
  no longer lists a Postgres integration matrix that CI does not run.

### Corrected contract — consumer migration required

- Removed the permission-named subject-set behavior. 0.17.0 routed such
  subjects through the permission evaluator, and 0.16.3's `rebac.roles`
  documentation and `imply` already wrote `includes: role#effective_member`
  edges, so consumers upgrading from either release are affected.
  Relationship subjects may reference a declared relation (`group:id#member`),
  never a computed permission (`role:id#effective_member`). Schema loading and
  tuple writes reject that shape. Checking a permission or evaluating a
  `relation->permission` arrow remains supported.
- Runtime role hierarchy uses `relation includes: role` and
  `permission effective_member = member + includes->effective_member`.
  `rebac.roles.imply` writes a direct child-role object. Resource schemas
  likewise grant a plain role object and arrow to its `effective_member`.
- Consumers must migrate their schema and corresponding tuples together.
  Rewrite known implication edges from `@role:id#effective_member` to
  `@role:id`; move computed-role grants to the matching direct role relation.
  Preserve caveats, context and expiration. There is no generic suffix rewrite
  or automatic deletion of incompatible grants. See the role-hierarchy upgrade
  guidance in `docs/ARCHITECTURE.md`.

The native membership API, model-owned subject identity, filtered live field
and attribute backings, and cache-freshness protections introduced in 0.17.0
remain available. The original 0.16.3 FK/SQL scoping and encoded-ID optimizations
are retained.

## [0.17.0] — 2026-09-13

### Added

- `rebac.memberships`: direct `member`-tuple grant, exact (caveat-aware)
  revocation and enumeration for any container type; `containers_of` accepts
  Django lookups on the container so callers filter in SQL. `rebac.roles`
  composes it and keeps owning role-spec parsing and hierarchy.
- Model-owned subject identity: a `RebacMixin` model converts to a `SubjectRef`
  from its own `Meta.rebac_resource_type` / `rebac_id_attr`, optionally as a
  subject set via `Meta.rebac_subject_relation` (`rebac.E011` checks it).
  `rebac.resources.model_for_subject_type` is the single inverse mapping used
  by field/attribute backing and `resolve_subjects`.
- Live filtered ORM relation paths (`rebac:field={"path":...,"filters":...}`)
  and scalar attribute-backed containers (`rebac:attribute=...`), with shared
  parsing, persistence, direct evaluation, enumeration and lazy SQL scoping.
- `rebac.schema.introspection.named_object_refs`, `relation_is_writable`,
  `live_backed_resource_types` and `accessible_is_exact`.
- `rebac.W009` warns about case-insensitive collations on text attribute
  columns (best effort).
- Migration `0004_field_backing_path`, which rewrites stored field backings to
  the new `path` key (see Changed).

### Changed

- **Stored field-backing key.** `SchemaRelation.backing` spells the Django
  lookup path `path` instead of `attname` (`FieldBinding.path`). Run
  `manage.py migrate` (migration 0004 rewrites existing rows), then an
  ordinary `manage.py rebac sync`, which refreshes the provenance hash; admin
  edits under `no_update` are still reported as drift. The loader accepts only
  the new key.
- **Type prefix applies to every generated identity.** With
  `REBAC_TYPE_PREFIX` set, the configured user, group and anonymous subject
  types and `@rebac_subject` types are prefixed like model resource types.
  Prefixed deployments must declare the prefixed subject types in their
  schema and migrate stored subject tuples (no automatic retyping).
- **Decision-cache bypass is per resource type.** `LocalBackend` declines to
  cache decisions only for resource types that can reach live field or
  attribute backing (conservative schema reachability), instead of for the
  whole schema; transaction and expiration bypasses are unchanged.
  `rebac.backends.local.mark_relationships_changed()` is the LocalBackend seam
  that invalidates decisions after out-of-band row changes (the `post_delete`
  cascade uses it); it is not part of the top-level `rebac` export surface.
- **Relationship garbage collection on delete.** Deleting a `RebacMixin` row
  now removes every tuple naming it, as resource or subject, in both storage
  modes on the deleting alias. Denormalized deployments can drop their manual
  `post_delete` `Relationship.objects.filter(...).delete()` sweep.
- `RebacPermissionsMixin` adds no unconditional superuser shortcut; it walks
  the configured backend chain. `REBAC_SUPERUSER_BYPASS` governs
  `RebacBackend`, so that backend must be in `AUTHENTICATION_BACKENDS` for the
  permission-level bypass to apply.
- Permission-named subject sets (`type:id#permission`) resolve through the
  permission evaluator.
- Arrows through field- or attribute-backed relations cost a bounded number
  of queries in direct checks when the schema declares no caveats and no
  built-in actor terms; otherwise they keep the per-target tri-state walk.
- Unsaved `RebacMixin` instances raise `NoActorResolvedError` when used as a
  subject, as unsaved users already did.
- `FieldBinding`, `ConstBinding` and `AttributeBinding` no longer carry a
  `kind` attribute; the class is the discriminator and the codec owns the
  persisted `kind` key.
- Backing directive JSON is rendered with `ensure_ascii=False`, matching the
  project's JSON convention; output remains byte-stable.

### Removed

- The unimplemented `REBAC_SYNC_DJANGO_GROUPS` setting. Use live field backing
  for Django-owned membership or native membership tuples as the sole store.

## [0.16.3] — 2026-09-12

### Fixed

- Compile the queryset expiration predicate against the application clock
  (`timezone.now()`) rather than the database clock (`Now()`). The graph and
  enumeration paths already filter expiry with `timezone.now()`, so the SQL
  path could previously disagree with `accessible()` inside the app/DB
  clock-skew window; both strategies now bind the same instant.
- Resolve tuple-derived grants for non-native identities from the queryset's
  own database alias instead of the default one, so the ids and the
  surrounding `EXISTS` subqueries agree on where relationship rows live. Only
  affects multi-database setups; single-database projects are unchanged. The
  tri-state-evaluator sub-branches remain a documented boundary — see
  ARCHITECTURE.md "Open questions" (multi-database relationship resolution).

### Removed

- `REBAC_PK_IN_THRESHOLD` setting. It had no readers after local queryset SQL
  scoping became schema-driven rather than size-driven; tuning it changed
  nothing. Projects that set it can drop it (unknown settings are ignored).

## [0.16.2] — 2026-09-12

### Fixed

- Match Django's SQL-expression parameter tuple contract under current strict
  type checking. Version 0.16.1 was tagged but its PyPI publication was blocked
  by this type-check failure; 0.16.2 includes the encoded-ID corrections below.

## [0.16.1] — 2026-09-12

### Fixed

- Resource fields that encode their SQL values into different public IDs now use
  Django's conversion for tuple-derived grants. Sharing and exclusions no longer
  compare encoded wire IDs to raw database values. Use this release instead of
  0.16.0 when a resource ID field has a custom converter or virtual storage.
- Native FK columns own structural arrow membership, even when the target has
  an encoded public ID or a non-PK resource identity. Large field-owned corpora
  remain in SQL; only explicit tuple-grant branches needing conversion enumerate.
- Converted tuple branches resolve at SQL compilation, preserving revocation in
  pending scopes. Downstream caveats and recursion retain whole-expression
  fallback, including the negative arm of exclusions.
- Restore the established whole-type grant shortcut to avoid expensive redundant
  predicates on broad role scopes. Skip impossible direct/wildcard/subject-set
  reads according to the declared relation alternatives.

## [0.16.0] — 2026-09-12

### Added

- Local queryset authorization compiles acyclic, non-caveated permissions to
  native SQL predicates. Field ownership, tuple sharing, subject sets, arrows,
  constant roles, unions, intersections and exclusions no longer enumerate all
  readable resource IDs in Python. Both relationship storage modes are supported.
- Permission predicates remain lazy and retain actor/action rebinding and
  aggregate cardinality. Tuple revocation before SQL evaluation is reflected in
  pending queries and scoped subqueries, without a permission-result cache.
- Other backends retain the existing resource-enumeration path. Recursive and
  caveated expressions fall back as a whole to the conservative evaluator;
  explicit `accessible()` enumeration and write authorization are unchanged.

### Fixed

- Same-definition permission-alias cycles terminate in the enumeration fallback,
  matching the existing individual-check rule that denies a repeated branch.

## [0.15.2] — 2026-09-05

### Fixed

- Persisted permission schemas belong to each evaluator and database connection.
  Concurrent requests no longer replace each other's schema or decision cache.
- Read-only work inside Django `atomic()` reuses its schema snapshot instead of
  rebuilding the entire AST for every field or prefetched relation. Native SQL
  writes, bulk updates and manual savepoint rollback invalidate retained schemas;
  outer rollback and reused Atomic objects cannot retain temporary grants.
  Permission decisions remain uncached inside transactions.
- Same-connection bulk schema edits also invalidate autocommit snapshots. Changes
  committed by another connection remain visible at the next evaluator boundary.
- Manually managed transactions bypass decision caching as well, preventing a
  rolled-back grant from surviving in an evaluator. Snapshot observers and their
  no-op transaction markers are removed on scope exit without disturbing other
  Django SQL wrappers or commit callbacks.

### Clarified

- Application-defined mutating SELECT functions and direct driver writes require
  explicit evaluator invalidation; standard ORM and Django-cursor DML are observed.

## [0.15.1] — 2026-09-05

### Fixed

- Permission-aware prefetches preserve unprotected terminal relations after
  protected prefixes. Both string paths and explicit `Prefetch` objects retain
  their complete lookup, including custom querysets and `to_attr`, while each
  protected prefix keeps its actor scope and field gates. This prevents dropped
  prefetches and per-row lazy queries without propagating root sudo to related rows.

## [0.15.0] — 2026-09-05

### Added

- Public `rebac.schema` source resolution, canonical source-preserving rendering,
  allowed-subject rendering and `Definition.extend()` editing. Source rendering
  preserves headers/directives and local field/constant bindings; SpiceDB export
  explicitly uses `include_backing=False`. The management command shares these
  APIs instead of maintaining a second renderer/resolver.
- `permission_object_sources()` reports statically named positive object sources,
  including const bindings, arrows, subject sets and cycles. It is schema
  introspection, never authorization.
- Public `resource_id_attr()` and `subject_id_attr()` exports retain distinct
  resource and actor setting fallbacks.
- Documented top-level `RebacManager` and `RebacQuerySet` imports are exposed
  lazily without loading Django model classes during app initialization.
- `QuerySet.scoped()` returns an eagerly scoped clone for SQL projections and
  subqueries, pinning its resolved actor. `scoped_for_aggregate()` adds explicit
  fail-closed behavior without an actor, independent of strict mode, and disables
  instance field redaction. Callers still own projection-axis validation and
  the cardinality of their own SQL joins.

### Changed

- Django and its development stubs are constrained to the supported 6.0.x
  line. Fresh installations cannot silently select an unverified Django
  feature release with incompatible ORM and admin hooks.
- **Security hardening (alpha contract changes):** actor-scoped bulk upserts
  (`bulk_create(update_conflicts=True)`) and unmapped DRF actions now fail
  closed. Configure custom DRF actions through `rebac_action_map`, and use
  checked saves or explicit sudo for bulk conflict updates.
- `REBAC_UNIVERSAL_ADMIN_ROLE` now defaults to `None`. Set an application-owned
  role reference to enable the lint; the standalone engine no longer assumes
  a particular consumer's admin namespace.
- Normal schema sync preserves stale policy rows and reports drift. Deletion
  requires `--force-overwrite`, with `--yes` in non-interactive runs as specified.
- LocalBackend reads current database-visible state for freshness tokens and
  rejects `AT_EXACT_SNAPSHOT`, which requires historical relationship storage.
  Older tokens no longer hide newer deny relationships.
- DB-backed schemas refresh per request/evaluator scope or unscoped public
  backend operation, so policy edits in other workers take effect on the next
  scope. This adds one schema load per scope; recursive reads reuse the AST.
- LocalBackend bypasses decision caching inside database transactions and for
  schemas declaring expiring relationships. This prevents grants surviving
  rollback or tuple expiry; relationship mutations invalidate decisions across
  backend instances and nested evaluator scopes.
- CI and `make check` now gate formatting, strict mypy, and Pyright as well as
  lint and tests. Contributor requirements match Python 3.14 / Django 6.0;
  Celery docs now state that automatic propagation is not shipped.
- Tag publication runs the full verification chain and strict distribution
  metadata checks before uploading to PyPI, and retains the built artifacts.
- `roles_reaching()` delegates to object-source introspection. It now follows
  arrow-to-relation and subject-set targets and omits exclusion-right branches
  from positive role classification. Named sources may still be ineffective due
  to tuples, intersections or caveats; this helper must not authorize access.
- Explicit actors override ambient sudo on both eager projection APIs, matching
  normal queryset actor precedence. Explicit queryset sudo still bypasses scope.

### Fixed

- The documented top-level `RebacManager` and `RebacQuerySet` imports now
  resolve lazily, preserving Django app-loading safety.
- Channels adapter documentation now limits the mixin to async consumers;
  synchronous Channels consumers do not await its connection hooks.
- Stored caveat parameters take precedence over request context; invalid
  boolean inputs and non-boolean caveat results cannot become truthy grants.
  Relationship writes and reads enforce the declared caveat/expiration shape,
  and `with expiration` parses as a relation modifier. Preflight virtual tuples
  cannot bypass required caveats; their current shape supports only explicitly
  uncaveated subject alternatives.
- Conditional or built-in exclusion branches cannot over-grant resource
  lookups; expired arrow edges are absent, and reverse subject lookups check
  the complete permission rather than treating candidate tuples as grants.
- Evaluator caches cannot reuse another backend's grants or conflate boolean
  and numeric context values. Nested context values safely bypass caching.
- Expired schema overrides stop granting through warm schema and evaluator
  caches. Subscription invalidation refreshes schema snapshots too, and
  transaction-local policy grants cannot remain cached after rollback.
- Explicit queryset actors now carry through `create()` / `bulk_create()`;
  bulk inserts enforce create permission. Save/delete signals share the same
  actor resolver, so ambient sudo cannot override a pinned actor.
- Every materialized copy of a joined related row receives actor stamping and
  field redaction. Async iteration and projections no longer inherit root sudo
  across protected relationships; expression aliases cannot hide guarded reads.
- Async iterator field discovery and projection guards run in the worker thread,
  preserving field redaction when schemas must be loaded from the database.
- Strawberry subscription caches clear at each emission; GraphQL scopes retain
  inherited freshness tokens and propagate writes back to HTTP middleware.
- MCP streams restore the consumer's actor between chunks and during cross-task
  cleanup; malformed explicit identity cannot fall back to an ambient actor.
- ASGI middleware resolves Django's lazy session user and probes superuser
  status through a worker thread, avoiding synchronous ORM access on the loop.
- DRF honors per-view action mappings and keeps empty scoped lists valid.
- Changing actor/action or applying sudo to an eagerly scoped queryset replaces
  its old authorization restriction while preserving caller-authored predicates.
  Lazy queryset clones also remove stale scope predicates before re-evaluation.
- Boolean and SQL set combinations apply the left queryset actor/action policy
  to every operand, including for native SQL subquery compilation. A combined
  unscoped branch can no longer bypass the eager scope; rebinding replaces each
  operand restriction without mutating source querysets. Empty-query boolean
  fast paths retain the left actor. Boolean combinations with plain unscoped
  QuerySets now raise TypeError because Django can return the unscoped operand
  itself; combine REBAC querysets instead. SQL set combinators support plain
  operands by applying policy to each underlying model query.
- Numeric CEL literals and source columns following string literals survive
  schema parsing and rendering.


## [0.14.1] — 2026-07-17

### Fixed

- Corrected the role-reach documentation in `docs/ARCHITECTURE.md` and
  `rebac.roles`, which claimed that granting a role lights up a permission on
  every row of a type with no per-resource rows. A pinned-id `#member` allowed
  subject is a *grantable* subject: the grant opens the permission only on
  resources carrying a linking tuple, and the local backend never synthesises
  one. Const-backed relations remain the tuple-free path for role reach.
  Documentation only — no behaviour change.

## [0.14.0] — 2026-07-02

### Added

- Added `RebacMixin.unsudo()`, which clears an instance-level sudo pin and
  returns the instance without binding an actor. `with_actor(actor)` remains the
  bind-and-clear path for code that wants to leave sudo under a concrete actor.
- Added `RelationshipReadError` for registry-mode relationship reads that use a
  denormalized wire field in an expression surface the library cannot translate
  cleanly.

### Fixed

- Registry relationship storage now translates denormalized wire field names
  through `Q(...)` filters, `values()`, `values_list()`, and `order_by()`.
  Consumers can use the natural relationship read shape in both
  `REBAC_LOCAL_BACKEND_STORAGE` modes instead of branching on field layout.

## [0.13.0] — 2026-07-02

### Added

- Public effective-actor resolution for instances and querysets via
  `effective_actor(strict=False)`, returning the resolved actor and whether
  evaluation is unscoped. The private queryset resolver remains as a
  compatibility wrapper for one minor release.
- Mode-agnostic relationship query helpers for filtering, ordering, and
  projecting relationship rows across denormalized and registry-backed storage.
- Generic `resolve_subjects()` reverse lookup for `SubjectRef` values registered
  with Django models.
- Persisted-schema introspection helpers for permission dependencies and
  role reachability.

### Changed

- Instance permission checks now route actor resolution through the same public
  helper used for observation, with explicit pinned actors taking precedence
  over ambient sudo while per-instance sudo remains a bypass.

### Fixed

- `check_new()` now injects schema-derived const-backed relationship tuples into
  the virtual overlay used for create checks, and rejects caller-supplied tuples
  for const-backed relations. This closes the parent-specific create over-grant
  that could occur when callers fell back to type-level create checks.

## [0.12.1] — 2026-06-26

### Fixed

- **`evaluator_scope` tolerates cross-context teardown.** The scope's
  `ContextVar` reset raised `ValueError: Token was created in a different
  Context` when the scope was entered in one context and torn down from
  another — e.g. a Strawberry `on_operation` extension whose `AsyncExitStack`
  drives teardown while an error unwinds. The reset failure then masked the
  real operation error (such as an invalid GraphQL `where`), making it
  undebuggable. Cleanup now swallows that cross-context `ValueError`; the
  `ContextVar` is discarded with its context, so nothing leaks.

## [0.12.0] — 2026-06-23

### Added

- **`.for_write()` queryset/manager verb.** A named shorthand for
  `.on_field_deny("allow")` for the load-then-mutate case: resolving an
  update/delete target must materialise every column of the row, so
  `read__<field>` redaction must not hide columns from the loaded instance —
  yet the row must still be one the actor may access. `for_write()` turns field
  redaction off for that queryset while leaving actor **row** scope intact (the
  scope filter is still applied on materialisation). It grants no write
  permission of its own; the pre-save / pre-delete checks still run. Reach for
  it when `REBAC_FIELD_READ_MODE` is `"redact"` / `"omit"` and a redacted column
  must not be hidden from the row being written.

### Changed

- Project metadata: authorship transferred to Angee, Inc. (`hi@angee.ai`) and
  the repository moved to `https://github.com/ang-ee/django-zed-rebac`.
  Homepage, documentation, and issue-tracker URLs in the package metadata
  updated accordingly. No code or API changes.

## [0.11.1] — 2026-06-15

### Fixed

- **Async/aggregate scoping holes (unscoped reads).** Two `RebacQuerySet`
  paths summarised or streamed rows outside the actor's scope:
  - `aiterator()` — Django builds the async row iterable directly instead of
    routing through the overridden sync `iterator()` / `_fetch_all`, so
    `async for row in qs.as_user(u).aiterator()` returned rows `u` could not
    read. Now overridden to apply the scope filter, actor stamping,
    field-visibility redaction, and `rebac_select_related` guards (DB-touching
    steps run off the event loop via `sync_to_async`).
  - `aggregate()` / `aaggregate()` — computed against the query without
    materialising rows, so `qs.as_user(u).aggregate(Count("pk"))` counted the
    whole table. Now applies scope first; this closes the hole in **both** the
    sync `aggregate()` and the async `aaggregate()` wrapper.
- Hardened the audit fallback executor's `atexit` shutdown to tolerate
  interpreter-teardown ordering — when the stdlib's own `concurrent.futures`
  atexit hook runs first, `submit()` is skipped instead of raising "cannot
  schedule new futures after shutdown".
- `LocalBackend.check_access` on an empty `resource_id` (the model-level "may
  this subject create a new row of this type?" gate the `pre_save` create
  signal relies on) now honours resource-independent grants — the built-in
  `authenticated` / `anonymous` actors and const-backed arrows — by evaluating
  the permission against the not-yet-persisted row. Previously a permission
  like `create = authenticated` denied every create because no accessible row
  existed yet. Relation-based create permissions (`create = owner`) still
  resolve through the `accessible()` fallback, and row-dependent terms evaluate
  `False` against the empty id so nothing is spuriously granted.

### Notes

- No separate async manager API is needed: Django implements the rest of the
  async ORM surface (`aget` / `acount` / `aexists` / `afirst` / `aupdate` /
  `adelete` / `acreate` / `__aiter__` / `ain_bulk` / …) as `sync_to_async`
  wrappers around the sync methods `RebacQuerySet` already overrides, so
  scoping is inherited and the `current_actor()` ContextVar carries into the
  worker thread. `await Post.objects.as_user(u).aget(...)` enforces directly.
  See ARCHITECTURE.md § Open questions #3.

## [0.11.0] — 2026-06-15

### Added

- Added the FastMCP adapter `rebac.mcp.rebac_mcp_tool` (proposal 0004): a
  decorator that resolves the already-authenticated actor from the MCP request
  context, checks the target permission, and only then runs the tool body.
  Authentication stays the transport's job; the decorator only authorises.
  Exported `rebac_mcp_tool`, `default_actor_resolver`, and
  `get_mcp_actor_resolver` (lazily from the top-level `rebac` package). Actor
  resolution is pluggable via `REBAC_MCP_ACTOR_RESOLVER`.
- Actor resolution is **ctx-first, ambient fallback**: the per-call request
  context (`ctx.request_context.meta["actor_subject"]`) is the explicit
  identity and outranks the ambient `current_actor()` ContextVar, so a leaked
  ambient actor cannot override the authenticated caller.
- Create-shaped actions (`action="create"`) route through `rebac.check_new`
  and accept a `create_relations` mapping (relation name → the call argument
  holding the subject the new row would point at, as a canonical ref string),
  so a relation/arrow-based create permission (e.g. `create = parent->write`)
  can authorise a not-yet-persisted row.
- Sync functions, coroutine functions, and async generators (streaming tools)
  are all supported; the body runs inside `actor_context(actor)` so any
  queryset it builds scopes to the resolved actor without re-resolving it.
- The adapter is SDK-neutral — it reads the FastMCP context shape by
  duck-typing and never imports the `mcp` SDK. Added the optional `mcp` extra
  (`pip install django-zed-rebac[mcp]`) for running an MCP server alongside it.

### Fixed

- `default_actor_resolver` returns `None` on a missing **or malformed**
  `actor_subject`, so bad request metadata is a clean fail-closed deny rather
  than an uncaught `ValueError` (500).
- A `create`/`id_arg` parameter whose default the caller omits no longer
  targets a bogus `<type>:None` row — it falls back to `resource_id` / the
  singleton `"*"`.
- A `CONDITIONAL_PERMISSION` result fail-closes but now names the missing
  caveat parameters in the raised `PermissionDenied` so the caller can retry
  with context.
- The MCP `Context` is located by the conventional `ctx` / `context`
  parameter name, then by an argument whose type name is `Context` **and**
  that carries a `request_context` attribute, so an unrelated argument of some
  other `Context`-named class is not mistaken for the context.
- `hide_id_arg` emits a warning when set (documented no-op against FastMCP
  1.27) instead of silently doing nothing.

## [0.10.0] — 2026-06-01

### Added

- Added const-backed (synthetic) relations via `// rebac:const=<id>`: a relation
  that resolves to one fixed object id for every row of the declaring type, with
  no stored tuple and no model field. This is the schema-level "static
  relationship" SpiceDB never shipped (issues #346 / #1266); `LocalBackend`
  synthesises the edge at evaluation time. The canonical use is a universal-admin
  arrow — `relation admin: angee/role // rebac:const=admin` with
  `permission read = owner + admin->member` — so admin reach is one role
  membership, not one `Relationship` row per resource.
- Added `ConstBinding` AST node, parser support, `SchemaRelation.backing`
  round-tripping for `{"kind": "const", "target_id": ...}`, and `rebac.E009`
  system-check coverage for const bindings on types with no Django model.
- `// rebac:const=<id>` accepts the full SpiceDB object-id grammar (hyphens,
  leading digits / ULIDs / sqids, and `/ _ | = +`), not just Python-identifier
  ids — a target id like `role-admin` no longer silently parses as un-backed.
- Two new system checks for const-backed relations: `rebac.E009` now also rejects
  a const relation whose **target type** has no schema definition (a typo that
  would otherwise silently deny), and `rebac.E010` rejects const arrows that form
  an evaluation **cycle** (which would recurse to the depth limit on every check)
  — both caught at `manage.py check` / `rebac sync --check` time.

### Fixed

- Tuple writes/deletes to const-backed relations now raise `SchemaError`
  (the relation is synthetic and holds no tuples).
- Const-backed relations referenced **directly** in a permission expression
  (`permission read = admin`) and surfaced via `lookup_subjects` now resolve
  to the fixed const target; previously only the arrow form (`admin->member`)
  was wired up, so the direct/`lookup_subjects` paths silently denied even the
  const target subject. `accessible()` over a direct const reference likewise
  returns every row of the source type when the const target grants.
- The Strawberry-Django optimizer now honours **ambient** sudo: `_pin_current_actor`
  leaves a queryset unscoped when `is_sudo()` is active (the `ActorMiddleware`
  superuser bypass or an explicit `sudo()` block), not only when a sudo reason is
  stamped on the queryset. Previously the optimizer re-pinned the current actor
  and silently defeated the bypass at the queryset layer.

### Performance

- A granting const arrow now reports `grants_all()` as the whole-type grant it
  is, so queryset scoping takes the unrestricted path (adds no filter) instead
  of enumerating every row of the source type into an `id__in` clause. Since the
  arrow's target object is fixed, this is a single check rather than a full-table
  materialisation — important for "admin sees everything" reads at scale.

### Tooling

- Added `pyright` to the `dev` extra and a `[tool.pyright]` config; `src/` is now
  clean under both `mypy --strict` and `pyright` (Django reverse-manager / FK
  `_id` / dynamic-manager gaps are bridged with typed `TYPE_CHECKING`
  annotations and narrow per-line ignores, since `pyright` has no django-stubs
  plugin).

### Notes

- Like field-backing, const-backing is a `LocalBackend` synthesis with no SpiceDB
  equivalent; a SpiceDB backend would need the edge materialised as tuples.

## [0.9.0] — 2026-05-30

### Added

- Added explicit field-backed structural relations via
  `// rebac:field=<field>`, allowing `LocalBackend` to resolve forward FK and
  one-to-one relations from Django model fields instead of duplicate
  `Relationship` rows.
- Added `SchemaRelation.backing`, parser/AST support, and `rebac.E009` system
  checks for field binding mismatches.
- Added `auth/user` target support for field-backed relations, honoring
  `REBAC_USER_ID_ATTR`.

### Fixed

- Field-backed relations now fail loudly if their declared binding cannot
  resolve instead of falling back to stale stored tuples.
- Tuple writes/deletes to field-backed relations now raise `SchemaError` with
  the Django field to update instead.

### Documentation

- Documented field-backed relations in the ZED and architecture guides, added
  proposal 0005, and recorded SpiceDB projection/reconciliation as phase 2.
- Updated the README roadmap summary to include the 0.8 relation-loading,
  Strawberry-Django optimizer, and 0.9 field-backed relation work.

## [0.8.0] — 2026-05-29

### Added

- Added `rebac_select_related()` and `rebac_prefetch_related()` queryset /
  manager helpers for permission-aware relation loading. Guarded
  `select_related` keeps to-one JOIN performance while raising before an
  unreadable related row can serialize; protected prefetches are rewritten to
  actor-scoped `Prefetch` querysets.
- Added the `strawberry-django` extra and
  `rebac.graphql.strawberry_django.RebacDjangoOptimizerExtension`, a
  Strawberry-Django optimizer wrapper that preserves upstream `only`,
  `annotate`, `select_related`, and `prefetch_related` optimizations while
  routing protected relations through the REBAC helper surface.

### Documentation

- Removed proposal docs for work already shipped in code and recorded in this
  changelog: registry storage, evaluator/Zookie/Strawberry, and field-level
  read gates.
- Added proposal 0004 for the not-yet-implemented MCP tool adapter.
- Clarified that `SpiceDBBackend` remains roadmap work and that registry
  storage is still opt-in in 0.8.0.

## [0.7.0] — 2026-05-29

### Added — field-level read gates (proposal 0003)

- Added `REBAC_FIELD_READ_MODE = "allow" | "redact" | "omit" | "raise"` and
  `.on_field_deny(mode)` for queryset/manager field-read deny behavior.
  Schema permissions named `read__<field>` now redact denied fields at
  materialisation time when enabled; `"omit"` also records
  `_rebac_omitted_fields` for projection layers. `"raise"` is accepted for
  forward compatibility and degrades to `"redact"` with system check
  `rebac.W008`.
- Added instance helpers `denied_read_fields()`, `with_field_deny()`, and
  `redacted()` for explicit single-row projection with caveat context.
- Redacted fields are excluded from full saves and fail closed when explicitly
  named in `save(update_fields=[...])`, preventing a presentation-time `None`
  from overwriting stored data.
- Projection querysets that would return gated fields directly now fail closed
  in enforced modes, and iterator-based model materialisation applies the same
  redaction pass as normal queryset evaluation.

### Changed

- Factored shared field-gate discovery into
  `rebac.schema.walker.field_gated_actions(definition, verb)` and reused the
  evaluator-aware `accessible()` routing for both row scoping and field
  visibility.
- `REBAC_LINT_BARE_PREFETCH` now defaults to `True`, so bare relation
  prefetch checks run by default unless explicitly opted out.

### Fixed — authorization hardening

- Public LocalBackend relationship writes now validate the relation and
  subject shape against the installed schema before persisting rows. Stale
  invalid relationship rows are ignored by checks and accessible-resource
  enumeration.
- Create preflight now validates virtual relation candidates against relation
  type unions before evaluating permissions.
- Bulk queryset update/delete guards now scan the affected rows through a
  system context, preventing unreadable rows from disappearing from the guard
  while still being mutated.
- Schema sync now routes relation and permission rows through the shared row
  sync path, recomputes row hashes from actual payloads, prunes stale
  package-managed definitions/caveats and child rows, and rejects duplicate
  definitions/caveats across installed app schemas even during targeted
  package syncs.
- Model resource identity resolution now consistently honours
  `Meta.rebac_id_attr` across object refs, managers, signals, mixins, auth,
  DRF filtering, and field visibility.
- DRF permission and filter helpers now prefer the ambient current actor over
  `request.user`, keeping grant-backed agent flows scoped to the resolved
  actor.

### Internal — test coverage

- Added a dedicated LocalBackend end-to-end suite with fake users/resources
  covering public backend methods, caveated checks, grant/revoke lifecycle,
  queryset read scoping, protected field reads/writes, and agent grant
  shorthands.

## [0.5.0] — 2026-05-23

### Changed — Django 6.0+ only (BREAKING)

- Minimum supported Django is now **6.0** (was 4.2). The `4.2` and
  `5.2` trove classifiers are dropped and `dependencies` pins
  `django>=6.0`. This lets the engine rely unconditionally on the
  async session API (`SessionBase.aget` / `aset`), `transaction.aatomic`,
  and the 6.0 async stack without runtime feature detection.

### Removed — pre-1.0 deprecation shims

- Deleted `rebac.actors.accessible_cached`,
  `enable_accessible_cache`, and `disable_accessible_cache`. These were
  0.4-era aliases kept behind a `DeprecationWarning`; per CLAUDE.md's
  "no backwards-compat shims during 0.x" rule they're removed outright.
  Use `rebac.evaluator.current_evaluator()` / `evaluator_scope()`
  directly.

### Internal — strict typing

- The package now type-checks clean under `mypy --strict` with
  `django-stubs` (added as a dev dependency and wired through the mypy
  plugin); both `src/` and `tests/` are covered. `RebacQuerySet` /
  `RebacManager` are generic over the model so the actor verbs preserve
  the concrete row type through chaining. No runtime behaviour change.

### Added — dual-mode (sync + async) `ActorMiddleware`

- `rebac.middleware.ActorMiddleware` now advertises both
  `sync_capable = True` and `async_capable = True`. At install time it
  detects whether Django passed a coroutine `get_response` and (via
  `asgiref.sync.markcoroutinefunction`) marks itself as awaitable, so
  Django routes through the new `__acall__` coroutine instead of
  wrapping the sync `__call__` in `async_to_sync`. In a pure-async
  stack this collapses the sync↔async thread sandwich that previously
  produced the doubled "During handling of the above exception, another
  exception occurred" traceback on client-disconnect `CancelledError`.

  The async path mirrors the sync path exactly — same `evaluator_scope`,
  `zookie_scope`, and `sudo(reason="superuser-bypass")` brackets (all
  three are ContextVar-only, safe inside `async def`). Two refinements
  are async-only:

  - Zookie **session transport** uses `request.session.aget` / `aset`
    so the session load never forces a synchronous DB call when running
    under ASGI.
  - The configured `REBAC_ACTOR_RESOLVER` may now be declared
    `async def`; the async path awaits it. The sync path is unchanged
    and continues to call the resolver synchronously.

  No setting changes, no migration. Sync-only deployments see no
  behavioural difference.

### Added — `asudo` / `asystem_context` / `aemit_audit_event`

- `rebac.asudo(reason=...)` and `rebac.asystem_context(reason=...)` —
  ``@asynccontextmanager`` siblings of ``sudo`` / ``system_context``.
  Same audit-row guarantee, same ContextVar bookkeeping, but the
  ``KIND_SUDO_BYPASS`` row is written through
  ``PermissionAuditEvent.objects.acreate`` so the INSERT runs on the
  event loop instead of via the sync ORM. Async views, async tasks,
  and the dual-mode `ActorMiddleware` should reach for these in
  preference to the sync helpers.
- `rebac.aemit_audit_event(...)` — async variant of
  `emit_audit_event`. ``defer_to_commit=False`` awaits ``acreate``
  directly; ``defer_to_commit=True`` registers the on-commit callback
  via ``asgiref.sync.sync_to_async(transaction.on_commit,
  thread_sensitive=True)`` so callers using ``transaction.aatomic()``
  see the same connection that holds their atomic block — the
  on-commit hook lands in the right transaction's queue, not on a
  fresh worker thread with its own (uncommitted) connection. Pure
  autocommit callers see the equivalent immediate-write behaviour
  the sync :func:`emit` already offers.
- ``ActorMiddleware.__acall__`` now opens the superuser bypass via
  ``asudo`` instead of the sync ``sudo`` → worker-thread audit hop.
  The worker-thread fallback in ``rebac.audit._write_now`` stays as a
  belt-and-braces safety net for any sync ``sudo()`` reachable from
  an event loop, but the supported path for new async code is
  ``asudo`` / ``aemit_audit_event``.

## [0.4.0] — 2026-05-22

### Added — preflight against not-yet-persisted resources

- **`rebac.check_new(*, subject, action, resource_type, relationships=None,
  backend=None, context=None) -> CheckResult`** — three-state preflight
  for create-style permissions. Authorises a row *before* it exists by
  evaluating the schema's permission expression against a caller-supplied
  virtual `relation → subjects` overlay. Arrow hops walk into the real
  target via `backend.check_access`, so caveat-conditional outcomes on
  the target propagate as `CONDITIONAL_PERMISSION` with the union of
  missing parameter names. Built-in actor terms (`anonymous` /
  `authenticated`), subject-set candidates (`auth/group:eng#member`
  inside a virtual relation), `<type>:*` wildcards, the `+ & -`
  operators, sub-permission references, and `REBAC_DEPTH_LIMIT` are all
  honoured via the shared walker.

  Documented in `docs/ARCHITECTURE.md § check_new`. Free function by
  intent — SpiceDB ships no "check with proposed tuples" RPC, so this
  deliberately lives outside the `Backend` ABC. A SpiceDB-mode
  implementation in 0.5+ will likely use a write-then-rollback
  sub-transaction strategy.

### Added — `Backend.schema()` abstract method (BREAKING for external subclasses)

- **`Backend.schema() -> Schema`** — promoted from a `LocalBackend`
  private to an ABC method. Mirrors SpiceDB's `ReadSchema`; required by
  engine-side semantic checks (notably `check_new`) that walk
  permission expressions before any row exists. `SpiceDBBackend`
  carries a `raise NotImplementedError` stub until 0.5 wires
  `Client.ReadSchema()`. **External `Backend` subclasses must
  implement `schema()`** — adding the abstract method without a
  fallback is intentional, per CLAUDE.md's "no backwards-compat shims
  during 0.x" rule.

### Changed — shared AST walker (`rebac.schema.walker`)

- Refactored `LocalBackend._eval_permission`'s permission-expression
  dispatcher into a reusable, injection-shaped tri-state walker at
  `rebac.schema.walker`. Operator precedence, sub-permission cycle
  detection, depth bookkeeping, `OR/AND/MINUS` tri-state combinators,
  and the `anonymous` / `authenticated` built-in actor matching now
  live in one place. `LocalBackend` and `check_new` both go through it
  via caller-supplied `resolve_relation` / `resolve_arrow` callbacks.
  Pure internal restructure — no behaviour change for existing
  `check_access` / `accessible` callers.

## [0.3.2] — 2026-05-18

Follow-up patch addressing review findings against 0.3.1.

### Added

- **`RelationshipFilter.caveat_name`** — filter form is now
  caveat-aware (wildcard-on-empty, same as the other fields).
  Closes the gap where 0.3.1 added a singular caveat-exact delete
  but the plural/filter form still couldn't target by caveat at all.
- **Audit target string includes caveat** — `_format_target` now
  appends ` with <caveat_name>` when the relationship is caveated, so
  grants/revokes of caveated rows are distinguishable in the audit
  log from their uncaveated counterparts.

### Changed

- **`rebac.roles.grant` / `imply` wrap write + read-back in
  `transaction.atomic()`** — closes the `Relationship.DoesNotExist`
  window where a concurrent `revoke` between the upsert and the
  follow-up `.get()` could surface a spurious exception.
- **`rebac.roles.revoke` / `unimply` wrap presence-check + delete in
  `transaction.atomic()`** — the returned `0`/`1` count is now
  consistent within the same transaction snapshot rather than
  best-effort across two queries.
- **`LocalBackend.delete_relationship` / `delete_relationships` wrap
  their operations in `transaction.atomic()`** — for parity with
  `write_relationships` and to make the snapshot-then-delete sequence
  in the public helpers atomic with the backend write.
- **`chain_resolvers` docstring no longer claims pickle-safety** —
  the returned closure is not actually picklable. Re-clarified as
  intended for module-level assignment + dotted-import via
  `REBAC_ACTOR_RESOLVER`.

### Documentation

- `docs/ARCHITECTURE.md` public-API surface now lists
  `delete_relationship`, `chain_resolvers`, `bearer_token` and notes
  the deliberate SpiceDB divergence of singular
  `Backend.delete_relationship` (to be lowered through
  `WriteRelationships` with `OPERATION_DELETE` in 0.4).

## [0.3.1] — 2026-05-18

### Added — composable actor resolvers

- **`rebac.chain_resolvers(*resolvers, terminal=default_resolver)`** —
  compose multiple actor resolvers into a single callable. Tries each
  resolver in order; the first non-`None` `SubjectRef` wins. Falls
  through to `terminal` (default: `default_resolver`) when every
  supplied resolver declines. Pass `terminal=None` to disable the
  fallback. Lets downstream addons stack alternative credential paths
  (bearer-token → API key, service header → service account, …)
  without re-deriving the user/anonymous resolution that the library
  already ships.
- **`rebac.bearer_token(request)`** — parse a `Bearer <token>` value
  out of `request.META["HTTP_AUTHORIZATION"]`. Case-insensitive scheme
  match per RFC 7235; returns an empty string when no Bearer
  credential is present so callers can short-circuit on falsiness.
  Pairs with `chain_resolvers` so downstream resolvers don't
  re-implement header parsing.

Both helpers are exported at the top level (`from rebac import
chain_resolvers, bearer_token`) and also available on
`rebac.actors`.

### Added — `Backend.delete_relationship` (singular)

- **`Backend.delete_relationship(tuple_: RelationshipTuple) -> Zookie`**
  — a singular companion to the filter-shaped
  `delete_relationships(filter_)`. Where the filter form treats empty
  `optional_subject_relation` / `caveat_name` as wildcards ("don't
  filter on this field"), the singular form treats them as **exact
  values**, so callers can delete one specific shape without
  collaterally removing subject-set or caveated rows that share the
  rest of the key. Exposed at the top level as
  `rebac.delete_relationship`. `LocalBackend` implements;
  `SpiceDBBackend` stubs to match the existing
  `delete_relationships` stub.

### Changed — `rebac.roles` mutations route through public helpers

- `grant` / `revoke` / `imply` / `unimply` now call
  `write_relationships` and `delete_relationship` instead of bare ORM
  `get_or_create` / `filter().delete()`. Side-effect: every role
  mutation now emits the standard `KIND_RELATIONSHIP_GRANT` /
  `KIND_RELATIONSHIP_REVOKE` audit row and stamps a zookie into the
  ambient freshness ContextVar — the role layer was previously the
  only mutating surface that bypassed those.

## [0.3.0] — 2026-05-17

Three substantial feature drops since 0.2.0: built-in anonymous subject + role
helpers, registry-shaped relationship storage (proposal 0001), and a per-request
permission evaluator + Zookie freshness propagation + Strawberry/Channels
adapter for GraphQL-over-WebSocket subscriptions (proposal 0002).

### Added — auth/anonymous + `rebac.roles` (initial 0.3 cycle)

- **Built-in anonymous subject.** `auth/anonymous:*` ships alongside
  `auth/user` and `auth/group`. The default resolver returns it for
  unauthenticated requests; schemas reference it as the
  `auth/anonymous:*` wildcard or the bare `anonymous` schema keyword.
  Configurable via `REBAC_ANONYMOUS_TYPE`.
- **`rebac.roles` convention helpers** — `grant` / `revoke` /
  `roles_of` / `members_of` plus `imply` / `unimply` / `implies_of` /
  `implied_by_of` for runtime-editable role hierarchy. Wraps the
  GCP-style "role as a resource" pattern; grants are `Relationship`
  rows on `<namespace>/role` objects.
- **`AllowedSubject.id` schema-side specific ids.** Type unions can
  now reference single objects via the `<type>:<id>` /
  `<type>:<id>#<relation>` shapes — the canonical universal-admin
  pattern (`angee/role:admin#member`). Constrained to identifier-shaped
  ids at the parser level.
- **`rebac.W004` universal-admin lint** — warns when a
  `<namespace>/role` definition is missing the universal-admin role's
  `#member` subject in its `member` type union. Configurable via
  `REBAC_UNIVERSAL_ADMIN_ROLE` (default `"angee/role:admin"`).
- Configurable auth middleware: `REBAC_AUTHENTICATION_MIDDLEWARE`
  (default `"django.contrib.auth.middleware.AuthenticationMiddleware"`)
  lets frameworks that replace Django's stock auth middleware tell
  rebac's `E003` / `E004` order checks which path to look for.
- Parser accepted top-level keywords as relation and permission names.
  In 0.42.4 the parser remains unchanged; `rebac.W023` warns where SpiceDB
  refuses these names. SpiceDB permits `use` but reserves `relation`,
  `permission`, `definition`, `caveat`, `nil` and `with`.

### Added — proposal 0001 (registry storage shape)

- **`REBAC_LOCAL_BACKEND_STORAGE = "denormalized" | "registry"`** —
  selects between the historical four-CharField shape (default in
  0.3.x) and a new `RelationshipRegistry` shape with two integer FKs
  into a shared `RebacResource` table, with FK-CASCADE cleanup when the
  backing Django row is deleted. The index-density rationale from this release
  is superseded by 0.42.4: use denormalized storage.
- New models `rebac.models.RebacResource`,
  `rebac.models.RelationshipRegistry`, manager
  `RelationshipRegistryManager` (string-kwarg translation), helper
  `rebac.models.active_relationship_model()`.
- New management subcommand `python manage.py rebac migrate-storage
  --to registry [--from denormalized] [--batch N] [--dry-run]`.
  Bidirectional, idempotent, parity-checked. For current migration guidance,
  use `--to denormalized` (0.42.4).
- New settings: `REBAC_LOCAL_BACKEND_REGISTRY_BATCH_SIZE` (default
  `5000`).
- New system checks: `rebac.E006` (invalid storage value),
  `rebac.W005` (historically a migrate-to-registry recommendation, reversed in 0.42.4, when on
  `denormalized`).
- Cascade signal handler `_rebac_cascade_resource` (registry mode
  only).
- Registry storage was opt-in in 0.7.0. The current roadmap retains
  denormalized and removes registry in 1.0.

### Added — proposal 0002 (evaluator + Zookie freshness + Strawberry/Channels)

- **`PermissionEvaluator`** — per-scope LRU cache for `check_access`
  and `accessible` calls. Bounded by `REBAC_EVALUATOR_CACHE_SIZE`
  (default `10_000`). Conditional results never cached; per-call
  explicit `consistency` / `at_zookie` bypass cache. The evaluator
  rides on `_current_evaluator` ContextVar — async-safe across
  `asyncio.create_task` / Strawberry resolvers.
- **`current_evaluator()` / `evaluator_scope()`** — public API in
  `rebac.evaluator`. `ActorMiddleware` opens a scope per request;
  `RebacExtension` opens one per GraphQL operation (per emission for
  subscriptions).
- **Zookie freshness ContextVar** — `current_zookie()`,
  `record_zookie()`, `zookie_scope()`, `effective_consistency()` in
  `rebac.consistency`. `write_relationships` / `delete_relationships`
  auto-record the post-write Zookie; subsequent reads auto-upgrade
  to `Consistency.AT_LEAST_AS_FRESH`. Uses an internal `_NO_SCOPE`
  sentinel so writes outside an open scope don't leak across
  requests/tests.
- **Backend ABC `at_zookie` parameter** — `check_access`,
  `accessible`, `lookup_subjects` accept `at_zookie: Zookie | None`
  for freshness-pinned reads. LocalBackend translates to
  `written_at_xid <= cutoff` on every Relationship read in the
  evaluation walk. `write_relationships` returns a Zookie whose
  token equals the batch's actual max-xid watermark.
- **Cross-request Zookie transport** — `REBAC_ZOOKIE_TRANSPORT`:
  `"none"` (default), `"header"` (`REBAC_ZOOKIE_HEADER_NAME`,
  default `X-Rebac-Zookie`), `"session"`
  (`REBAC_ZOOKIE_SESSION_KEY`, default `_rebac_zookie`).
- **`rebac.graphql.strawberry` adapter** — behind `[strawberry]`
  extra (`pip install django-zed-rebac[strawberry]`).
  `RebacExtension` (per-operation evaluator + Zookie scope; mirrors
  state onto `info.context.rebac_evaluator` / `.rebac_zookie`) and
  `RebacChannelsConsumerMixin` (actor resolution at WS handshake).
  Subscription invariants: actor connection-scoped, evaluator +
  Zookie per-emission, so revoked grants take effect on the next
  tick.
- New system checks: `rebac.E007` (invalid Zookie transport value),
  `rebac.W006` (session transport without `django.contrib.sessions`).

### Fixed

- **`build-zed` emitter no longer drops `AllowedSubject.id`.** Both
  the rendered output and the deterministic sort key now include
  the specific-id slot. Pinning regression tests added.
- Parser emits a clearer `ParseError` when a specific-id isn't
  identifier-shaped (`role:42`, `role:obj-admin`, `role:sub/admin`).
- `_builtin_actor_matches` in `LocalBackend` now delegates to
  `actors.is_anonymous_actor` instead of reimplementing the
  predicate inline.
- `to_subject_ref(user)` where `user.is_authenticated` is False now
  raises `NoActorResolvedError` instead of silently downgrading to
  the anonymous actor. The request-path resolver still fails safe
  via its existing `except NoActorResolvedError` branch.
- Narrowed `except Exception` in `check_universal_admin_in_roles` to
  `(DatabaseError, RuntimeError)`; broader exceptions now log at
  DEBUG rather than being silently swallowed.
- Dropped per-instance resolver cache + `setting_changed` receiver
  in `ActorMiddleware`. `get_actor_resolver()` is cheap and
  `app_settings` already invalidates on settings changes.

### Deprecated

- `rebac.actors.accessible_cached` — alias for the evaluator's
  `accessible()`; emits `DeprecationWarning` (once per process).
- `rebac.actors.enable_accessible_cache` /
  `rebac.actors.disable_accessible_cache` — aliases for
  `evaluator_scope()` enter/exit. Same single-shot
  `DeprecationWarning` pattern. **Removed in 0.5** alongside the
  denormalized storage path.

### Documentation

- `ARCHITECTURE.md` gains "Storage modes" (proposal 0001) and
  "Per-request evaluator + Zookie freshness" (proposal 0002)
  sections.
- `ARCHITECTURE.md` and `docs/ZED.md` reference `REBAC_ANONYMOUS_TYPE`
  consistently with the new spec.
- `README.md` highlights bullets for the storage modes and the
  GraphQL/WebSocket-aware evaluator + Zookie freshness.
- Two new proposal docs landed under `docs/proposals/`.

### Stats

353 tests pass (up from 240 at 0.2.0). 113 new tests across the cycle.

## [0.2.0]

Prior releases — see git history.
