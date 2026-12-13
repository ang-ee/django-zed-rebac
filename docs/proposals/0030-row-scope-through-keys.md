# Proposal 0030 — Row scope through keys

**Status:** Proposed

## The contract

`REBAC_ROW_SCOPE = "keys"` is an experimental way to express a model row's
permission as Django lookups on its keys. The reference is the same read with
`REBAC_ROW_SCOPE = False`, with the same policy, actor and choices. On unchanged
data the two return the same rows, cold and warm.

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
intercept the read. The public `queryset_filter` signature stays the same.

| Origin | Where the scope is prepared | Treatment |
|---|---|---|
| `root` | A terminal fetch, iteration, count, existence test or aggregate through `_apply_scope_in_place` with `executing` set. This includes an ordinary fetch of a multi-table child. | Lower the executing statement's own WHERE. |
| `candidates` | `_held` for `held` and `held_many`, and the candidate in the row-scope-first check. | Same forms and omissions as a root. A check miss continues to the ordinary point decision. |
| `embedded` | Nested WHERE operands and set operands of an executing query, application calls to `scoped()` or `scoped_for_aggregate()` making eager clones, and application calls to `LocalBackend.queryset_filter`. | Lower with the reference profile and declared parent types, subject to the isolated snapshot rule below. |
| `other` | Every permission or field projection, including `permission_expression` on a multi-table child and the `Exists` fallback over another concrete model. The projection states its purpose before calling `scoped_for_aggregate()`. | Compile with reason `origin`. |
| `other` | Both `SubjectIdentity` branches (named subject and correlated row subject), enumeration including the model branch of `accessible`, and subject lookup. | Compile with reason `origin` wherever a scope is prepared. |
| `other` | A write statement, selection of the rows a bulk write acts on (`_rows_in_scope`), any scope rendered during a model write on the alias, and **every caller that states no purpose**. | Compile with reason `origin`. |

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

Two functions decide eligibility before emitting SQL or looking up a kept
statement. Neither constructs a trial fallback.

### Policy

For a type and action, read the **original effective reach**, opening aliases,
including relations, subject sets and every declared arrow target. Evaluate
this function once per policy, independently of the reader, profiles, pins
and data. It neither builds with nor changes the fallback compiler. An empty
table cannot erase a policy obstacle. For example, an unused generic parent
arm that reaches a lineage backing still counts as `backing`.

| Reason | Obstacle in the reach |
|---|---|
| `exclusion` | Any subtraction, including behind an alias. An omission on the excluded side could admit. |
| `recursion` | A key in `program.recursive` or `program.alias_cycles`. The compiler owns convergence and depth. |
| `caveat` | A relation permits a caveated subject. |
| `expiry` | A relation is declared `with expiration`. |
| `override` | An override tags an arm or site. Its expression identity and deadline belong to the compiler. |
| `backing` | An attribute or lineage backing on the row's own relation, an unenforced or non-identity foreign key, a non-integer key, or a backing outside the forms below. Reverse, multi-hop and many-to-many paths stay here until L2d, generic keys until L4a. |
| `subject-shape` | A wildcard or fixed id on a set or arrow, a relation-qualified arrow, or a subject set whose relation is backed or whose nesting the form cannot express. |
| `anchor-routes` | An anchor cannot cover every storable type, or routes indistinguishable on the row disagree on the actions at the end, including the empty set. This also covers steps that fail only the route rule below. |

### Operation

At render, examine the operation and the form it would need. The policy
supplies the physical graph. Apply the route test to the actions remaining
under this scope's choices. A result that depends on those choices cannot
be remembered as a property of the policy. Observed absence never makes an
unsupported policy eligible.

| Reason | Obstacle at this render |
|---|---|
| `origin` | The effective origin is `other`, including an update or delete compiler or `in_model_write` on this alias. |
| `alias` | A required lookup would cross databases, including the relationship rows or a key path's target. |
| `subject-shape` | The actor is a subject set, anonymous or lacks an id. |
| `caveat` | The operation carries a caveat context. |
| `pinned-choice` | The builder cannot apply a pinned selection or reach answer exactly as the compiler does, including at any prefix of an anchor route. |
| `size` | The **expanded** form exceeds a limit on subselects, nesting levels or bind parameters. Count each inline expansion through a diamond and this render's actual candidate slots and binds. |

A fallback uses the existing compiled statement unchanged, including
`compiler.holds(key, at, Bound.LOWER)`, its errors, depth limit, statement
clock and bounds. The builder never anticipates, catches or translates an
error of that path. Count the reason even on a kept-statement hit.

### Delegation

Until L10 an obstacle keeps the whole permission compiled. L10 permits one
arm to use the compiler's own target id set alongside lowered arms only for
a **positive, unfiltered, untagged arrow outside every intersection**. Its
target's sole obstacle must be `backing` for lineage or an attribute, or
`recursion`. Use the operation's own `Compiler` with its current path, pins
and memos intact. Never copy or reset them. For example, a union can then
delegate its lineage-backed folder arm and lower its other parent arm.

Any other backing obstacle or another reason anywhere in the target reach
keeps the whole permission compiled. So do `exclusion`, `caveat`, `expiry`,
`override`, `subject-shape`, `anchor-routes`, `size`, `pinned-choice`, `alias`
and `origin` anywhere in the decision.

## The forms

Django builds every statement. The conditions below are Django lookups on
the current row, with uncorrelated subqueries below it. They add no join to
the selecting query. A target id set is a queryset, never a list of grants
read into Python.

**One definition, two emitters (L2s).** Factor the compiler's stored-relation
shape and identity rules once. Both emitters use that definition on the
active relationship layout. Emit a single use inline. For repeated uses,
name the condition once through the compiler's existing id-set emitter.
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
| Stored subject set | Nest the same lookup on the set's relation under `subject_id__in` | Match the typed relation at every level, including a role holding a group. Each membership must still hold. Fall back and count unsupported sets. |
| Stored arrow | `identity__in` the live link rows' resource ids with the target condition on their subjects | Read both the link and target in the statement, including tuple-only targets. Never apply profile absence to the link. |
| Enforced forward key | `fk_id__in` the target ids, directly the relationship lookup for a stored target relation | One target type, one enforced FK or one-to-one to its identity, integer keys and single-valued source filters. Keep the filters and reject null links. A stored target needs no target-table join. |
| Column naming the actor | `Q(owner_id=actor)` with the source filters | Compare a plain subject of the declared type using its canonical native identity. A noncanonical id cannot match by coercion. |
| Reverse, multi-hop or many-to-many arrow | `pk__in` the primary keys from `ResolvedFieldBacking.queryset(target_ids=…)` | Constrain each arm's filters and target together in the same join inside that queryset. |
| Direct constant | The fixed subject equals the actor | Match the typed identity. This is distinct from following an arrow. |
| Fixed arrow such as `admin->member` | `Compiler.constant_target` for its fixed object | It calls `holds` with empty visits. Use it only for a proven row-independent target. Read an attribute-backed audience behind it live. |
| Filtered constant | Source `Q` AND the same constant condition | Retain the row filters even for a true target. A state such as `parentless` cannot yield ALL. |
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
  fence. A nested ALL retains its link, filters, null and existence guards.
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
return `pinned-choice`. A lowered scope can never be wider than the compiled
scope with those choices.

Ask no question a setting disables. In particular, `REBAC_CONSTANT_ARM_REACH`
off means no reach probes. With profiles enabled and applicable, the reference
profile is exact within its bounds of 1,000 rows per part and 64 sets. Beyond
them it may name a relation on every type or be absent. Only `root` and
`candidates` may refine this with one batched probe for exact stored relation
kinds in this permission's reach. Unknown differs from none. An `embedded`
scope uses the reference profile exactly, even past the bounds.

The existing statement key retains the policy and fence, actor shape, alias,
vendor, layout, depth, constraint, model, action, fold, inherited and reach
choices, slots, restrictions and aliases. Include the mode, effective origin,
profile projected on the permission's reach (including `PROFILE_ANY`), present
types per path, anchor declarations and readiness. Bind values afresh at each
render. A template hit never skips eligibility or a live guard.

## Parent types present

For a generic pointer or anchor, key the observation by **database alias,
concrete model, physical type column and content-type mapping generation**.
Each anchor type column has its own entry. One lazy ORM statement per key
per unit of work finds exactly which declared types occur in that column in
the probe's snapshot. A write through an owned path in this process updates
the unit's copy immediately with either value of `REBAC_EVALUATOR_SCOPE_REUSE`.
There is no age or renewal rule. The observation ends with the unit.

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

**The race (`KEYS.present-types`).** Another transaction can first store a
type in the column after the probe. Until the unit ends, a root or candidate
read can then miss a row that the compiled read would admit. It can never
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
missing target differs from a null pointer. The application owns this
invariant on every write. The library maintains nothing during writes and
trusts verified columns as stored, without rejoining the chain to check them.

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
declares one. Such a model ends a physical walk.

### Verification and readiness

`manage.py rebac check-anchors` walks **original parent pointers** for every
declaring model. Report drift from the physical end, cycles, dangling targets,
bad pairs (only one field null), null drift (a missing or unexpected null
end) and any parent whose type no relation over that pointer declares.
`--rebuild` rewrites in resumable key batches, parents before
children. A repeated rebuild is idempotent. Verification walks independently
of the rebuild.

- `--publish` requires a clean verification in that invocation. On the alias
  holding the model rows, record a digest of **all** declarations and the
  policy revision being published. Advance the policy generation through
  `SchemaGeneration.objects.advance` in the same transaction. The record
  identifies the resulting revision.
- `--withdraw` deletes the record and advances the generation in the same
  transaction on that alias. Both changes close every old kept statement
  and every old connection-prepared statement through the live revision
  fence, even on a connection that saw neither command.
- An anchored statement requires a live record matching the declarations
  and current policy revision on that database. A fresh read without one
  uses the unanchored generic form (`lowered:unanchored`). Adding
  or removing even one declaration can change other models' ends. When
  `rebac sync` or `migrate` finds a differing digest, it **withdraws** the
  record and advances the fence. Merely ignoring it would leave the old
  digest reusable. The existing `sync --check` trial still rolls back.
  Under a manual schema anchors are off.

**Rollback limit.** Before rolling back to a library that predates anchors,
run `rebac check-anchors --withdraw` on each affected database while the
anchor-aware version is still available. An older release cannot withdraw
the record when its writers stop maintaining the columns. If this step is
skipped and identical declarations return, the digest cannot reveal those
intervening writes. The library cannot close that gap automatically. On
re-adoption, rebuild as needed, verify again and publish before using anchors.

### The route rule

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
questions. A cycle encountered here falls back with `recursion`.

**Actions on a route.** Start with `S = {p}` at `T`. At each prefix open
same-type references using the compiler's pinned choices. For the next
parent type `Y`, take the union of actions that surviving arrows over this
pointer ask of `Y` from any action in `S`. Only positive, unfiltered, untagged
parent union arms outside intersections qualify. An ineligible step keeps
the compiled permission. Use the policy reason for the obstacle, such as
`override` for a tag or `exclusion` for subtraction. A filter or intersection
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

Reduce an end lookup only on proof from that end's rules under the same
pins. For example, `read` may reach `{read, comment, write, manage}` through
same-type references. Ask for all four unless another requested action
provably contains one as a positive union arm, directly or transitively.
A proof lost under a pin cannot justify a reduction.

**Why this works.** Following a positive parent arrow to a union distributes
over that union. The same link can witness either disjunct. Repeating the
distribution along a route yields one guarded own-rule alternative at
each prefix and the union of reached actions at the end. The verified
anchor identifies that end and asserts the intervening rows exist. Agreement
within a group makes the end alternative independent of which physical route
was taken. The first-hop and end guards select exactly that group. An empty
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
permission on the same unchanged data, including fallbacks. Compare id
multisets, distinct ids and an independent count, cold and warm, interleaving
readers and modes without resets. Compare each check and bounded API with
its own control, including missing identities. The specification exercises
both relationship layouts, aliases and policy changes. Compare errors and
refusals as well as answers. Missing measurements cannot count as zero.

Test revocation of each link between preparation and execution, the parent
type race, embedded negation, difference, zero-count filters and slices, and
a snapshot opened after an observation. Test publication, withdrawal, old
prepared statements, adoption, removal and re-adoption. Compare the anchor
form exhaustively with the compiler over a bounded family of three types
and two actions. Keep named cases for both diamonds, the counterexample,
a chain of three, direct ends with multiple actions, containment under pins,
an intermediate administrator revoke, null anchors and each refusal.

**Structure.** Beyond the application's query, a lowered scope contains only
the fence, one lookup per held arm, one key condition per key arm and one
live witness per constant arm. The required guards and any delegated target
belong to those conditions. Nothing else belongs in the scope. Assert one
end lookup per group and none inside `mid`, no repeated condition, no
removable arm, no unexpected fallback and no dispatch for a false root.
A direct share plus an enforced key to a stored relation needs just the
fence and two relationship lookups. Statement size and timings are evidence.
Acceptance has no latency target.
