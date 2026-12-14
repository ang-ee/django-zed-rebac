# Proposal 0030 — Row scope through keys

**Status:** Proposed

## The contract

`REBAC_ROW_SCOPE = "keys"` is an experimental way to express a model row's
permission as Django lookups on its keys. The reference is the same read with
`REBAC_ROW_SCOPE = False`, with the same policy, actor and choices. On unchanged
data the two return the same rows, cold and warm, provided every anchor used
by the statement satisfies the [physical walk invariant](#a-physical-walk).
An anchored read trusts the stored end.
[Drift can admit extra rows](#known-limit).

**A statement admits a row only on facts it reads itself.** An earlier read can
select a smaller statement. It can never admit a row. In particular, under
READ COMMITTED a grant or membership revoked and committed before the statement
starts contributes nothing, even to a queryset built before the revoke. Inside
an isolated snapshot each statement reads the facts visible in that snapshot.
[Proposal 0015 §5](0015-permissions-compiled-to-queries.md#5-subjects) stands.

Reader facts and observations of present parent types last at most one unit
of work (one evaluator scope, or a single operation outside a scope). None
carry over to the next unit. Policy structure and existing parameterized
statement templates can be reused. Each statement checks the live policy
fence and, when using an anchor, live readiness. Every write admission stays
live on the existing write path.

## Which scopes are lowered

Lowering replaces the compiler's ordinary row predicate with equivalent
conditions on the row. Each caller states its purpose **at preparation**.
The origin travels with the decision on the query (`_rebac_scope_for`), on
`_Scope` and into `_scope_statement` and its key. In this mode
`rowscope.predicate` returns `None` so the earlier correlated path does not
intercept the read.

The public boundaries supply the origin for application code. `scoped()`,
`scoped_for_aggregate()` and `LocalBackend.queryset_filter()` assert
`embedded`. Public `held()` and `held_many()` assert `candidates`. Their
public signatures stay unchanged. Library callers pass the origin explicitly
through a private parameter. The aggregate clone forwards it to the eager clone,
and the queryset hook forwards the decision's origin to the backend.
At the private preparation boundary an omitted origin means `other`.

| Origin | Where the scope is prepared | Treatment |
|---|---|---|
| `root` | A terminal fetch, iteration, count, existence test or aggregate through `_apply_scope_in_place` with `executing` set. This includes an ordinary fetch of a multi-table child. | Lower the executing statement's own WHERE. |
| `candidates` | Application calls to `held` and `held_many`, and the candidate in the row-scope-first read check. | Same forms and omissions as a root. A check miss continues to the ordinary point decision. |
| `embedded` | The three public scoping calls above and the nested WHERE and set operands of an executing read. | Lower with the reference profile and declared parent types, subject to the isolated snapshot rule below. |
| `other` | Every permission or field projection, including `readable()`, `permission_expression` on a multi-table child and the `Exists` fallback over another concrete model. Both projections using the aggregate clone pass `other` into it. | Compile with reason `origin`. |
| `other` | Joined-row admission and field gates, including their bounded checks with or without an evaluator. | Compile with reason `origin`. No new parent-type or exact-kind omission may cause a refusal or hide a field. |
| `other` | Both `SubjectIdentity` branches (named subject and correlated row subject), enumeration including the model branch of `accessible`, and subject lookup. | Compile with reason `origin` wherever a scope is prepared. |
| `other` | All write admissions, including cascaded deletes and bulk gates even outside `in_model_write`, selection of the rows a bulk write acts on (`_rows_in_scope`), write statements and any scope rendered during a model write on the alias. | Compile with reason `origin`. |

`_held` inherits the caller's purpose through `held_ids`, batching and
evaluator reuse. A candidate miss due to an omitted arm cannot be reused
for an `other` caller.

Require a test that fails if any library module calls one of the five
public entry points above without an explicit origin. Also test that an
unclassified call to `scope_expression` stays compiled with reason `origin`.

A stored decision keeps its origin. It can only be downgraded. A terminal
call on an eager clone keeps it `embedded`. Django's subquery flag downgrades
a `root` to `embedded` and does nothing else. In particular it cannot classify
a projection. A write context always rules out lowering, even for a stored
read decision.

An application may put an embedded scope under negation, in a difference or
in a zero-count filter. Losing an inner row can add an outer row. This is why
an embedded scope permits no new omission relative to the compiler, even if
a particular caller happens to use it positively.

## The fallback decision

Two functions decide eligibility before probing for omissions, emitting SQL
or looking up a kept statement. Neither constructs a trial fallback.

### Policy

For a type and action, read the **original effective reach**, opening aliases,
including relations, subject sets and every declared arrow target. Evaluate
this function once per policy, independently of the reader, profiles, pins
and data. It neither builds with nor changes the fallback compiler. The
result is a plan. It lists each obstacle by code and policy key, with
the cause of a backing refusal. Each delegation point names the rule
containing the arrow, the relation, the target key and all the obstacles
in the target's original reach. An empty table cannot erase any of them.

The **lowered reach** excludes the occurrences inside delegated targets.
If a second path reaches the same key outside those targets, its obstacles
remain. An empty list of remaining obstacles permits lowering. Where a
single reason is required, take the first of `exclusion`, `recursion`,
`caveat`, `expiry`, `override`, `subject-shape`, `backing` that remains.

| Reason | Obstacle in the reach |
|---|---|
| `exclusion` | A subtraction in the lowered reach, including behind an alias, unless it excludes the row flag described below. An omission on the excluded side could admit. |
| `recursion` | A key in `program.recursive` or `program.alias_cycles`. The compiler owns convergence and depth. |
| `caveat` | A relation permits a caveated subject. |
| `expiry` | A relation is declared `with expiration`. |
| `override` | An override tags an arm or site. Its expression identity and deadline belong to the compiler. |
| `backing` | An attribute or lineage backing on the row's own relation, an unenforced or non-identity foreign key, a non-integer key, or a backing outside the forms below. Reverse, multi-hop and many-to-many paths must bind each arm's filters and target in the same join. Generic keys must support a type guard and a lookup of existing target rows. |
| `subject-shape` | A wildcard or fixed id on a set or arrow, a relation-qualified arrow, a backed subject-set relation or more than two consecutive stored subject-set references. A grant to a role containing a group containing the actor uses two references. A third nested set falls back. |
| `anchor-routes` | For the anchored form only, the physical graph cannot cover every storable type or a step fails a structural requirement of the [route rule](#the-route-rule), such as an untagged but filtered parent arm. |

### Operation

At render, select the generic form for each model. If either the declaration
or matching live readiness is missing, use the exact unanchored form
(`lowered:unanchored`). It follows the original pointers and needs no route
agreement. Lack of readiness alone never sends the permission to the compiler.
Independent obstacles in the original reach still apply.

Only the anchored form consults route obstacles. The policy supplies the
physical graph. Check agreement **after** applying this scope's pins at
every prefix. Never cache that result per policy. Observed absence never
makes an unsupported policy eligible.

| Reason | Obstacle at this render |
|---|---|
| `origin` | The effective origin is `other`, including an update or delete compiler or `in_model_write` on this alias. |
| `alias` | A required lookup would cross databases, including the relationship rows or a key path's target. |
| `subject-shape` | The actor is a subject set, anonymous or lacks an id. |
| `caveat` | The operation carries a caveat context. |
| `pinned-choice` | The builder cannot apply a pinned selection or reach answer exactly as the compiler does, including at any prefix of an anchor route. |
| `anchor-routes` | In the selected anchored form, routes with the same first hop and end type disagree on the end actions after pinning, including empty against nonempty. |
| `recursion` | A policy generation published after the `rebac.E034` check introduces a cycle in the selected anchor graph. |
| `size` | The expanded outer form or the complete physical scope exceeds a limit. Count each inline expansion through a diamond and this render's padded candidate slots and actual parameters. |

The structural budget charges one subselect and one level per reference
to a delegated set. The physical budget includes the definitions behind
every reference. Before emission measure the lowered part and the compiler's
definitions in isolation, using the assembler's placement rules without
constructing expanded text. Check both a template registered with its
enclosing query and one rendered alone, including a second binding.
An unbounded expansion or a count above an inclusive limit gives `size`.
Measurements on a composed application policy set the structural limits
for PostgreSQL and SQLite. Both relationship layouts use the same limits.
We will review them when we measure the anchored form.

| Count | Maximum | Basis |
|---|---|---|
| Structural sub-selects on PostgreSQL and SQLite, including repeated inline copies | 512 | With profiles and present types inside an evaluator scope, the largest lowered form was a file read with 342 structural sub-selects. Unpruned forms above 512 were structurally larger than their compiled fallback. |
| Structural levels below the scoped row on PostgreSQL and SQLite | 16 | The composed policy reached 8 levels. In the adversarial arrow chains, SQLite first refused a lowered chain at 21 levels. |
| Structural sub-selects and levels on unmeasured vendors | 24 sub-selects, 8 levels | Includes MySQL and any vendor without a measured row. |
| Binds in the description and with definitions named | 32,766 | Use the connection's `features.max_query_params` if lower. Include padded slots and each copy of a JSON path. Charge each named definition once. |
| Binds written in place on backends counting CTE copies | Same bind limit | Include every occurrence through the complete definition graph. |
| Cursors written in place on those backends | 8,000 | The assembler's existing ceiling on FROM and JOIN items. |
| Nesting after placement | Record only | Counts nested SELECTs independently of expression height. |
| Expression height | SQLite connection's `SQLITE_LIMIT_EXPR_DEPTH` | Bound the peak during parsing and resolution, including left-associated connectors, nested predicates and the definitions behind references. Record only on other vendors. |
| Terms in one compound SELECT | SQLite connection's `SQLITE_LIMIT_COMPOUND_SELECT` | A delegated union can exceed this limit behind a single reference. Record only on other vendors. |

The enclosing query still faces the database's limits. The compiler also
limits SQLite expansion to 8,000 cursors and 2,000,000 characters. See
[Architecture, Known limits](../ARCHITECTURE.md#known-limits) for expression
depth, cursor copies and repeated binds.

A fallback uses the existing compiled statement unchanged, including
`compiler.holds(key, at, Bound.LOWER)`, its errors, depth limit, statement
clock and bounds. The builder never anticipates, catches or translates an
error of that path. Count the reason even on a kept-statement hit.
Every read prepares the same fixed-target answers as the compiler,
including when the policy cannot lower or the expansion exceeds a limit.
Every fallback uses the compiled template key for those choices and the
reference profile. For the same read, reader and origin, the SQL bytes and
ordered parameters must match compiled mode. The enclosing statement shares equal
id-set definitions with the same bound dependencies as in compiled mode.

### Delegation

Only a supported **field-backed arrow** may use the compiler's set of
target model rows. Check the incoming relation's identity, links and
existence independently. Apply its filters on the source side, in the
same join as the target on a multi-valued path. Stored and fixed arrows
retain their wire identities. A wire subject can have grants without a
model row. The row-independent fixed-target helper may start its own
traversal, but cannot supply a delegated row set.

Decide each occurrence along its entire path. Neither operand of an
intersection, an excluded operand nor a tagged subtree allows a cut.
The granting operand of a row-flag exclusion stays positive. Plan the
target first, at any depth. If it can lower with its own cuts, keep
those cuts. Otherwise delegate the target whole only when **all** its
original obstacles are lineage or attribute backings, recursion or
exclusion. Treat a recursive component as one boundary. Never look for
cuts inside it. Unsupported keys, unresolved backings, caveats, expiry,
overrides and unsupported subject shapes stay whole-permission refusals.
Operation refusals still apply to the entire scope.

Use the compiler's field-target traversal at its own row reference,
at LOWER, with depth possible, under the actual visits from the root.
Enter with the ordinary wildcard constraint, outside negation and
convergence. Keep the exact root point reference and apply its literal
or candidate choices before asking a target. Preserve the fold,
inherited selections, pinned answers, actor identity, even-exclusion
setting and reference profile. An inherited selection of the target
itself retains only its live witness. The compiler owns internal bound
flips and anti-joins. Neither refined kinds nor observations of present
types enter its predicates or memo. Separate inline and named memo
entries. Project the kept profile over the original reach, including
delegated dependencies and broad relation names.

Describe and size on a disposable compiler with that same configuration.
Ask the serving compiler once per surviving target key and projected
identity attribute at emission. Reuse that projection at each matching
occurrence under the common live gate.
A refused description leaves no definitions on the fallback compiler.
An empty target drops its arm. Preserve the compiler's planning bound
and the incoming form's existence check for an all-row target.

## The forms

Django builds every statement. The conditions below are Django lookups on
the current row, with uncorrelated subqueries below it. They add no join to
the selecting query. A target id set is a queryset, never a list of grants
read into Python.

**One definition, two emitters.** Factor the compiler's stored-relation
shape and identity rules once. Both emitters use that definition on the
active relationship layout. Emit a single use inline. For repeated uses,
name the condition once through the compiler's existing id-set emitter.
This includes a subject set reached both inside a live fixed check and
through a row, and an identical target already named inside a delegated
set. Sharing requires the same bound operands. A shared live witness
retains a `kept:witness` label for each inherited permission it checks.
A choice or a filter on the incoming link stays at that link.
The factoring itself leaves compiled statements unchanged.
`_Walk.stored_shapes` returns id strings and cannot serve as this definition.

Membership is two-valued, including under a caller's negation. Guard a
nullable reference and exclude null projected ids. A failed guarded conversion
is no match. Keep wire ids through tuple-only hops and use the compiler's
identity conversion on the tuple side only at a native boundary. Bind the
actor as a parameter in its proper domain on each render.

| Construct | Django form | Obligation |
|---|---|---|
| Stored relation on the row | `identity__in` the matching relationship resource ids | Match resource type, relation, subject type, suffix, fixed id, caveat alternatives and liveness. Read only live, uncaveated rows naming the actor, a declared wildcard of its type or a qualifying set. A wildcard is a row, never an all-row proof. Preserve the compiler's profile exceptions for wildcards and undecidable sets. |
| Stored subject set | Nest the same lookup on the set's relation under `subject_id__in` | Match the typed relation at each of up to two set hops, including a role holding a group. Each membership must still hold. |
| Stored arrow | `identity__in` the live link rows' resource ids with the target condition on their subjects | Read both the link and target in the statement, including tuple-only targets. Never apply profile absence to the link. |
| Delegated field target | Test membership in the compiler's target ids, with the source filters and link guards | One set per target key and projected identity attribute. Keep one type guard for generic alternatives. A set of existing rows needs no enclosing existence select. |
| Enforced forward key | `fk_id__in` the target ids, directly the relationship lookup for a stored target relation | One target type, one enforced FK or one-to-one to its identity, integer keys and single-valued source filters. Keep the filters and reject null links. A stored target needs no target-table join. |
| Column naming the actor | `Q(owner_id=actor)` with the source filters | Compare a plain subject of the declared type using its canonical native identity. A noncanonical id cannot match by coercion. |
| Reverse, multi-hop or many-to-many path, or a filter crossing a to-many relation | `pk__in` the primary keys from `ResolvedFieldBacking.queryset`. Pass the target rows' ids as `target_ids` for an arrow, or the canonical native actor operand as `target_operand` for an exact comparison. | Require integer primary keys on both sides. Constrain each arm's filters and target in one join inside its own source query. Two arms may match different rows. An arrow reads the target's own rows even when its condition holds for every row. |
| Direct constant | The fixed subject equals the actor | Match the typed identity. This is distinct from following an arrow. |
| Fixed arrow such as `admin->member` | `Compiler.constant_target` for its fixed object | It calls `holds` with empty visits. Use it only for a proven row-independent target. Read an attribute-backed audience behind it live. |
| Filtered constant | Source `Q` AND the same constant condition | Retain the row filters even for a true target. A state such as `parentless` cannot yield ALL. |
| Exclusion of a row flag, `X - r->p` | Keep `X` when the target is false. Otherwise require `X AND NOT COALESCE(filters, FALSE)`. | On the declaring model's own row only, require a unique, non-null resource identity. The site and arrow must be untagged. The filtered constant has one plain, uncaveated, unexpiring subject of that same type. Only positive combinations of `authenticated`, `anonymous` and `nil`, including aliases, may determine `p`. Retain enclosing links and existence guards. |
| Generic parent without a ready anchor | For each declared type, combine its content-type lookup with `parent_id__in` the matching target rows' primary keys | Keep the source filters. Use `ResolvedFieldBacking.generic_q` on the statement's alias. The target row **must exist there even for ALL**. Require existence once, through the target rows themselves. A dangling id, undeclared type or missing action contributes nothing. |
| Generic parent with a ready anchor | Guarded type and id lookups in [Anchors](#anchors) | Retain the first-hop guard and check end-row existence on the same alias. |
| Union, intersection, `nil` | Disjoin or conjoin `Q` objects, with `nil` false | A false conjunct makes the intersection false. |
| `authenticated`, `anonymous` | True under the fence, false, respectively | These are the built-ins for an eligible plain actor. |

## Constant arms and pinned choices

Classify the whole expression for the reader. The class selects a statement.
It never supplies a mutable permission fact to it.

- **ALL.** At the root a positive own witness still returns
  `_constant_statement` before the builder runs. It contains the fence and a
  live recheck of the constant arms. Unconditional truth still requires the
  fence. A nested ALL is the selected arm's **live condition AND its guards**
  (link, filters, null and existence checks). When another row points to
  a multi-table child, read that child even if its own primary key links
  it to a witnessed parent. The incoming key can outlive the child while
  a foreign-key constraint is deferred. A reader fact never makes the
  permission unconditionally true.
- **NONE.** Prove the entire expression false. An unknown profile or witness
  requires live evaluation. Where the compiler's `fold` omits the root's own
  constant arms, omit exactly those arms.
- **SOME.** Evaluate the remaining conditions on the row in the statement.
  The reader's object ids come from that statement's live lookups.

For a proved-empty root, Django's `EmptyResultSet` prevents dispatch of the
data statement. Check both the false predicate and zero dispatches. Elsewhere
false stays local, including in a candidate verdict, under OR or negation, in
an annotation or aggregate expression and in a set operand. A terminal
aggregate's own WHERE and a condition inside an aggregate have different
purposes. Preserve Django's empty-result semantics in both.

Preparation pins the own witness, inherited selections and known reach
answers. Use the compiler's own alias, path, fold and sibling-selection logic
at the root and at **every** type reached, including on anchor routes.
A pinned no folds only a granting arrow the compiler would omit. A qualifying
yes selects the same live arm and drops the same siblings as the compiler.

For example, a child scope selects only an inherited administrator arm. After
revocation the reader still holds a sibling grant on the parent. The selected
arm must fail its live recheck. Reopening the sibling would admit a child
the compiled scope denies. If the builder cannot reproduce the selection,
return `pinned-choice`. With the anchor invariant intact, a lowered scope
can never be wider than the compiled scope with those choices.

Ask no question a setting disables. In particular, `REBAC_CONSTANT_ARM_REACH`
off means no reach probes.

The existing statement key retains the policy and fence, actor shape, alias,
vendor, layout, depth, constraint, model, action, fold, inherited and reach
choices, slots, restrictions and aliases. For a lowering include the mode, effective origin,
profile projected on the permission's reach (including `PROFILE_ANY`), present
types per path, anchor declarations and readiness. Include any exact kinds
used to refine the profile. Bind values afresh at each render. A template
hit never skips eligibility or a live guard.

### Exact stored relation kinds

With profiles enabled and applicable, the reference profile is exact within
its bounds of 1,000 rows per part and 64 sets. Beyond them it may name a
relation on every type or be absent. Only `root` and `candidates` may refine
this with one batched probe for the exact `(resource_type, relation)` pairs
in this permission's reach. Unknown keeps the live arm. An `embedded` scope
uses the reference profile exactly, even past the bounds.

Apply [actor grant profile freshness](../ARCHITECTURE.md#actor-grant-profiles).
Keep answers per actor, policy and database within the evaluator scope.
Discard them on profile refresh or invalidation, including after a library
relationship write. While this thread has uncommitted relationship writes,
probe afresh at each compile and retain nothing until the transaction ends.
Explicit consistency or a Zookie requires a fresh read at that call.

**The race (`KEYS.exact-kinds`).** Suppose the reference profile names
`viewer` on every type. The probe finds no `viewer` grant on one type.
Another transaction then commits the actor's first such grant before the
statement runs. The compiled scope can see it while a root or candidate
read omits that positive arm until refresh or scope exit. The omission
can only remove qualifying rows before ordering and slicing. Every retained
grant and membership is still tested live. A candidate miss in a single
check still goes to the ordinary point decision.

## Parent types present

For a generic pointer or anchor, key the observation by **database alias,
concrete model, physical type column and content-type mapping generation**.
Each anchor type column has its own entry. One lazy ORM statement per key
per unit of work finds exactly which declared types occur in that column in
the probe's snapshot. Probe again only after invalidation or when a new
snapshot requires it. There is no age or renewal rule. The observation ends
with the unit.

A root or candidate read can omit positive arms for absent types. It must
still test the stored type and id for each retained arm. Presence can only
remove arms after eligibility has been established. It can never remove a
guard, a physical route, a cycle check or a reason to fall back.

An embedded read, a read with explicit consistency or a Zookie, and anything
rendered inside a write keep the declared types. The only exception for
using a presence probe on an exact read is **one isolated snapshot covering
both probe and use** on the alias. Both `snapshot.covers(alias)` and
`snapshot.isolated(alias)` must hold. Discard any observation made before
the snapshot opened and probe again inside it. Never carry that proof into
another snapshot. This exception cannot make a write eligible for lowering.

**Own writes.** Even an isolated transaction sees its own writes. The
[owned paths](../ARCHITECTURE.md#writes) are saves and deletes through
`RebacMixin` or `RebacTrackedMixin`, scoped and tracked queryset writes
(including bulk and owning base-manager writes), related-manager writes
and the changes their collectors make.
An insert, update or delete through these paths in this process that can
change the contents of a probed type column immediately discards its
observation, with either value of `REBAC_EVALUATOR_SCOPE_REUSE`. This includes
the anchor type column. Before using absence again, probe afresh or keep
all declared arms. Discard observations invalidated by a rollback too.

**Limit.** The consumer owns writes outside those paths, including raw SQL,
unowned bulk writes and database-side changes the owner cannot observe.
Keep them out of the interval between probe and use in the same transaction.
Otherwise the snapshot exception can omit a newly visible type even in an
embedded read, where negation can admit an extra outer row.

**The race (`KEYS.present-types`).** Another transaction can first store a
type in the column after the probe. Until invalidation or unit end, a root
or candidate read can miss a row the compiled read would admit. It can never
add a qualifying row. The lower bound applies **before** ordering and slicing.
A count or aggregate such as a sum of nonnegative amounts can be lower,
`held` can omit an id, and an ordered slice can return the next row in place
of the missing one. Test this race separately from equality at rest
(`KEYS.equal-rows`).

## Counting

The sweep, tests and measurement harness open a counting context. Outside
it nothing is counted. Separate three observations.

1. **Dispatched scopes.** `_Scope.as_sql` leaves a pending record with its
   rendered fragment. Django's `execute_wrapper` on the connection matches
   the fragment in the statement actually sent and claims the record. Count
   by resource type, action, origin and outcome (`lowered`,
   `lowered:unanchored`, `witness` or `compiled:<reason>`).
2. **Rendered, not sent.** Count unclaimed records here. Examples include
   `str(queryset.query)` and a branch Django discards.
3. **No rendered scope.** Count these paths where they occur. They include
   a proved-empty root sending nothing, structural delivery, the correlated
   branch while it exists and the point paths (witness, walk, evaluator hit
   and point statement).

Count builds, kept-statement hits and evictions separately in
`_Operation.statement`. A kept hit counts its dispatched outcome again
without another build. `rebac.rowscope.explain` reports a **prediction**
from the policy function for a fresh root, with an optional origin. It has
no operation or pins and cannot report what ran.

Include the plan's remaining obstacle codes on a compiled dispatch and
label a delegated arm `kept:delegated`. Record expanded selects, distinct
lookups, levels, binds, delegated definitions and references, the first
limit exceeded, and binds, cursors, length and nesting for named and
in-place forms. A refusal retains the completed counts. Measure compiled
controls in the counting context only. Export no SQL or parameter values.

## Anchors

### A physical walk

For a row `x` with a generic parent pointer, `end(x)` follows the physical
columns, independent of which arrows the policy follows.

- If `x` has no parent, `end(x)` is null.
- If the pointer names `p` and its model declares no anchor, `end(x)` is `p`.
- If `p`'s model declares an anchor, `end(x)` is the anchor value on `p`,
  namely `end(p)`. It is null if the chain runs out of parents before
  reaching a nondeclaring model.

The stored anchor must equal `end(x)`. Every intervening row must exist. A
missing target differs from a null pointer. Only the application's write
owner may change the chain or the stored end. It must preserve this invariant
for all affected descendants on every write, including moves and deletes.

### Known limit

**A drifted anchor can grant access the compiled walk denies**
(`ANCHOR.trust`). The library maintains no anchor on application writes.
The indirect end arm trusts the stored pair and the first-hop type. It
checks that the end row exists and grants the selected action, without
joining back to the first or any other intermediate row.

For example, let `T → U → A` reach a readable `A`. A generic pointer by
itself does not cascade a delete of `U`. If the writer leaves `T` pointing
to the deleted row with its anchor still naming `A`, the end arm can admit
`T`. The compiled walk stops at the missing `U`. A readiness record cannot
detect this drift. `check-anchors` reports the dangling pointer.

### Declaration and checks

Use Django field names in `Meta.rebac_anchor`. The key names the model's
`GenericForeignKey`. The value names either two stored fields (content-type
foreign key, object id) or the parent pointer itself.

```python
# Store the physical end separately.
class Meta:
    rebac_anchor = {"parent": ("anchor_content_type", "anchor_object_id")}
```

```python
# Each possible parent is already an end. Use the parent's two columns.
class Meta:
    rebac_anchor = {"parent": "parent"}
```

Check the declaration against the effective policy at each generation,
including on composed concrete classes, independent `Meta` declarations,
proxies and multi-table children. `rebac.E034` refuses any of the following.

- The pointer is not a `GenericForeignKey` of the declaring model.
- The pair lacks a content-type key or an id of the pointer's id type, or
  the paired columns disagree on nullability.
- The own-parent form has a possible parent that declares an anchor, or the
  graph of declaring types contains a cycle.
- The end type's content type differs from the canonical model the pointer
  stores. A proxy resolves to its concrete model and a multi-table child
  follows primary-key parent links to its topmost typed ancestor. The policy
  and pointer must refer to the same class.
- The end's resource identity differs from the primary key stored by the
  pointer without a declared conversion. Compatible column types alone
  cannot establish that the two ids name the same object.

`rebac.W025` warns when a model declares no anchor although a possible parent
declares one. Such a model ends a physical walk. On `check --database <alias>`
it also warns for each declared anchor without matching live readiness,
naming the model, pointer and database. Reads there use the unanchored form.
This check reads readiness metadata only. The command below verifies rows.

### Verification and readiness

`manage.py rebac check-anchors` walks **original parent pointers** for every
declaring model. Report drift from the physical end, cycles, dangling targets,
bad pairs (only one field null), null drift (a missing or unexpected null
end) and any parent whose type no relation over that pointer declares.
`--rebuild` rewrites in resumable key batches, parents before
children. A repeated rebuild is idempotent. Verification walks independently
of the rebuild.

Readiness on the alias holding the model rows requires a live record
matching two deterministic digests, one of **all anchor declarations** and
one of the **effective policy content**, including backings and overrides.
The generation UUID fences statements and is excluded from both digests.
Publishing identical content in a new generation closes old statements and
leaves readiness valid for new ones.

- `--publish` requires clean verification in that invocation. Under the
  policy writer's lock, revalidate the declarations against the exact
  policy revision being published. Refuse if validation fails or either
  digest differs from the inputs verified. Store both digests and advance
  the generation through `SchemaGeneration.objects.advance` atomically.
- `--withdraw` deletes the record and advances the generation in the same
  transaction on that alias. Both commands close every old kept or
  connection-prepared statement through the live generation fence, even
  on a connection that saw neither command.
- Each anchored statement checks both live readiness and its generation
  fence. A fresh read without a match uses the unanchored generic form
  (`lowered:unanchored`). Manual schemas always use that form for generic
  parents. An already prepared anchored statement whose fence fails admits
  nothing.
- Adding or removing even one declaration can change other models' ends.
  On a mismatch of either digest, `rebac sync` or `migrate` **withdraws**
  the record and advances the fence. Merely ignoring the record would
  leave it reusable if the old content returned. The existing `sync --check`
  trial still rolls back.

**When to withdraw.** Run `rebac check-anchors --withdraw` on each affected
database **before** changing a declaration, loading raw data, importing
outside the application's write path, repairing data or rolling back
writers. After the change, pause writes or serialize them with the rebuild,
verification and publication. Rebuild as needed, verify independently and
publish again before resuming anchored reads. Run `check-anchors` after
`migrate` on hosts enabling anchors.

**Rollback limit.** Withdraw while the anchor-aware version is still
available. A release predating anchors cannot withdraw the record when
its writers stop maintaining the columns. If this step is skipped and
identical declarations and policy return, neither digest can reveal the
intervening writes. Follow the same verification and publication procedure
on re-adoption.

### The route rule

Apply this rule only when the anchored form is selected. The unanchored
form tests each hop against its actual target and needs no agreement.

**Why the end alone is insufficient.** Suppose `T#p` follows its parent to
`U#q` or `V#q`. Both parent types can point to `A`. Only `U#q` follows
`A#read`. `V#q` asks only for a viewer on `V`, although another action on
`V` uses its parent. A reader with `A#read` and no grant on `V` must be denied
a child of that `V`. Testing only whether the anchor names a readable `A`
would admit it even with perfect anchors. Keep the first-hop type guard.
There is an end arm for `(U, A)` and none for `(V, A)`. A grant on `V`
itself can still admit the child through the intermediate row.

**Physical routes.** For each pointer take the union of the declared targets
of **every** relation backed by it. This must be a closed set of storable
types. Verification checks actual rows against it. If the graph cannot cover
that set, fall back with `anchor-routes`. Keep this graph per policy and
declarations, apart from action sets. Follow every path from `T` through
declaring types to a nondeclaring end, even where the policy stops asking
questions. `rebac.E034` rejects a cycle among declaring types. A cycle
introduced after that check gives the [operation-time fallback](#operation)
`recursion`. Ordinary permission recursion is independently an obstacle
in the original reach.

**Actions on a route.** Start with `S = {p}` at `T`. At each prefix open
same-type references using the compiler's pinned choices. For the next
parent type `Y`, take the union of actions that surviving arrows over this
pointer ask of `Y` from any action in `S`. Only positive, unfiltered, untagged
parent union arms outside intersections qualify. An ineligible step keeps
the compiled permission. Use the policy reason for the obstacle, such as
`override` for a tag or `exclusion` for an unsupported subtraction. A filter or intersection
that prevents only route compression falls under `anchor-routes`.

If nothing is asked, **carry the empty set all the way to the end**. An
inherited choice that suppresses the parent arrows empties the outgoing
set. Failure to apply the selection exactly is `pinned-choice`.

Group indirect routes by the two types observable at `T`, the first hop
`U` and end `A`. Equal nonempty action sets give one end arm. All empty
gives none. Any disagreement, including empty against nonempty, keeps the
whole permission compiled with `anchor-routes`.

Insert a common first hop into the counterexample to form the diamond
`T → X → U or V → A`. Now both paths have group `(X, A)`. The path through
`U` carries `{read}` and the path through `V` carries `{}`. The columns on
`T` cannot distinguish them. The whole permission must fall back to avoid
admitting the child under `V`. If both carried `{read}`, one guarded lookup
would suffice.

**Condition on the row.** Let `own(X, S)` be the union of the selected
rules of `X` for `S` with the arrows over that pointer removed. Let
`rows(X, S)` select existing rows of `X` holding **any** action in `S`,
using the ordinary target form or its permitted delegation. For each
prefix, `S'` is the action set at the next hop. Combine the following
alternatives by OR, omitting lookups for empty sets.

| Where | Condition |
|---|---|
| At `T` | `own(T, {p})` |
| For each first hop `U` declaring an anchor | `parent_ct = U` AND `parent_id` in the rows satisfying `mid(U, S')` |
| For each agreeing indirect group `(U, A)` with end actions `S` | `parent_ct = U` AND `anchor_ct = A` AND `anchor_id` in `rows(A, S)` |
| For each direct parent `A` that declares no anchor | `parent_ct = A` AND `parent_id` in `rows(A, S')` |

`mid(X, S)` consists of `own(X, S)` OR, for each next **declaring** hop
`Y` with nonempty `S'`, the guard `parent_ct = Y` AND `parent_id` in rows
satisfying `mid(Y, S')`. Thus `mid` collects only own rules along prefixes.
It never asks an end. A null anchor supplies no end grant and leaves these
own rules intact. Each end is asked once per group by `T`, and a direct
end is asked for **every** action that reaches it.

An end's own subtraction stays inside its target predicate. Containment
never looks through a subtraction. A delegated intermediate permission
that still follows the parent cannot serve as `mid` whole. Isolate its
own contribution exactly or fall back.

Reduce an end lookup only on proof from that end's rules under the same
pins. For example, `read` may reach `{read, comment, write, manage}` through
same-type references. Ask for all four unless another requested action
provably contains one as a positive union arm, directly or transitively.
A proof lost under a pin cannot justify a reduction.

**Why this works.** Following a positive parent arrow to a union distributes
over that union. The same link can witness either disjunct. Repeating the
distribution along a route yields one guarded own-rule alternative at
each prefix and the union of reached actions at the end. Under the anchor
invariant the stored pair identifies that end and all intervening rows exist.
Agreement within a group makes the end alternative independent of the route
taken. The first-hop and end guards select exactly that group. An empty
route contributes no end alternative. This argument permits neither moving
an intersection across hops nor discarding a filter or tag.

## What it replaces

Initially `False` stays the default and the correlated forms of
[proposal 0020](0020-switchable-read-mechanisms.md) retain their meaning.
The planned cutover makes `"keys"` the default and removes the correlated
form. At that point startup refuses `True`, `"named"` and `"always"` with a
message naming `"keys"` and `False`. The tested off switch `False` keeps
the compiled control. This cutover has not happened.
`REBAC_STRUCTURAL_PREFETCH` and `REBAC_BOUNDED_WALK` are outside this proposal.

## What it does not change

Point statements, `accessible`, `lookup_subjects`, both `SubjectIdentity`
routes, `permission_expression`, write scopes and field gates retain their
paths. Joined-row loading keeps its refusals. An unreadable required row
still fails the read. Every result contract stands, including three-state
checks, actor scope, bypass and disabled enforcement. With enforcement off
there is no permission work.

## What is deferred

Cached mode is deferred to [#133](https://github.com/ang-ee/django-zed-rebac/issues/133).
The open concerns include nonrepeating versions [#129](https://github.com/ang-ee/django-zed-rebac/issues/129)
and validation in the consuming statement [#130](https://github.com/ang-ee/django-zed-rebac/issues/130).
The other two are invalidation in the writing transaction [#131](https://github.com/ang-ee/django-zed-rebac/issues/131)
and complete dependency keys [#132](https://github.com/ang-ee/django-zed-rebac/issues/132).

## How it is accepted

**Equality.** `rebac sweep` compares both paths for every reader, type and
permission on the same unchanged data, including fallbacks. Establish the
anchor invariant wherever the anchored form is used. Compare id
multisets, distinct ids and an independent count, cold and warm, interleaving
readers and modes without resets. Compare each check and bounded API with
its own control, including missing identities. The specification exercises
both relationship layouts, aliases and policy changes. Compare errors and
refusals as well as answers. Missing measurements cannot count as zero.

**Specification.** The proposed `REBAC_SPEC_MECHANISMS=keys` selects
`REBAC_ROW_SCOPE = "keys"` with all other switches at their defaults.
Run the `SEM.*` SpiceDB contracts under this value on both layouts. Keep
the compiled control with `REBAC_ROW_SCOPE = False`.

Test every size limit at the maximum and one over, including repeated
diamonds behind one delegated reference and the actual candidate slots.
Compare delegated definitions to the reference compiler's under the
same choices, including nested exclusions, revoke races, broad profiles,
negated embeddings and shared targets. Check both identity domains, all
positions that forbid delegation and the deepest eligible cuts. Test two and three nested set
references. Revoke each link and nested witness in turn between preparation
and execution. Exercise both the parent-type and exact-kind races, including
public candidate misses followed by joined-row and field gates. Test
embedded negation, difference, zero-count filters and slices, and a
snapshot opened after an observation. Change a probed column inside that
snapshot with evaluator reuse both on and off.

Check both `rebac.W025` warnings. Test publication against a changed
policy, identical-content sync, withdrawal, old prepared statements,
adoption, removal and re-adoption. Test a missing generic target under
ALL on a second alias. Exercise the same ambiguous diamond with pins that
change agreement and with readiness withdrawn. Separately demonstrate the
trust limit by deleting an intermediate row without maintaining its
descendants.

Compare the anchored form exhaustively with the compiler over a bounded
family of three types and two actions. Keep named cases for both diamonds,
the counterexample, a chain of three, direct ends with multiple actions,
containment under pins, an intermediate administrator revoke, null anchors
and each refusal.

**Structure (`KEYS.structure`).** A lowered scope adds only the fence, one
lookup per held arm, one key condition per key arm and one live witness per
constant arm. Required guards, including live readiness for anchors, and any
delegated target belong to those conditions. Assert one end lookup per
nonempty group and none inside `mid`, no repeated condition, no removable
arm, no unexpected fallback and no dispatch for a root proved empty.
A direct share plus an enforced key to a stored relation needs just the
fence and two relationship lookups. On both layouts, compare each lowered
benchmark statement with its compiled control at the installed limits.
Neither the number of bound parameters nor the UTF-8 byte count may grow.
Include roots, embedded uses and every candidate width. Compare whole
statements embedding multiple scopes, including mixtures of lowered and
compiled scopes, after the assembler places their definitions.
In the acceptance workload, count
repeated reads of a fact or identical statements with identical binds
within one unit. Require zero repeats unless a write, a generation change
or a freshness rule requires another read. Statement size and timings are
evidence. Acceptance has no latency target.
