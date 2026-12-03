# 0026: Constant arms decided in reach

Status: **proposed**. Amended after review on 2026-12-02. The switch is registered but inert; the read
mechanism below is specified, not implemented. No performance or permission-test results are claimed here.

## Problem

A permission's own constant-arm witness chooses between its constant arms and its other grants. Proposal
0018 carries positive witnesses to targets reached through single-valued field arrows. Neither mechanism
decides each constant arrow throughout the permission's granting expression. An intersection or exclusion
stops own-arm discovery; a negative inherited witness leaves the target's complete permission in the
statement. A member can consequently pay to plan the same absent role grants, including their `includes`
closures, in every scope statement.

The design brief reports a prototype on **a composed application policy** of 185 types and 986 permissions:
one member's list scope fell from 94.5 KB of SQL and 112 MiB of PostgreSQL planner memory to 32.8 KB and
44 MiB, with identical rows. Deciding from the actor grant profile alone reached 70 KB. These are supplied
prototype measurements, not results reproduced by this proposal or a performance promise. The planner's
bound must survive the implementation, and its cost must be measured.

## Contract

**Safety and completeness.** At the lower bound in a granting position, replacing a constant arm by false,
or replacing a union by one of its arms with that arm's live recheck intact, is a subset of the ordinary
result whatever the answer is: correct, stale, rolled back or forced by a test. The answers decide
completeness (rows lost), never admission. The keeping rule and statement key preserve the intended choice
and completeness; the position guard preserves this subset property under composition.

### Switch and surfaces

| Setting | Default | Type | Purpose |
|---|---|---|---|
| `REBAC_CONSTANT_ARM_REACH` | `False` | `bool` | Experimental; specified, not implemented. Decide fixed-target questions in a scope's reach, folding negative constant arrows and optionally selecting a positive arm with its live recheck. Stale choices may narrow a read. The registered switch currently changes no read. |

The switch is declared in `rebac.conf` with `_bool(closed=False)` and is available through `app_settings`.
An invalid value means off and is reported by `rebac.E028`; the name is known to `rebac.W017`. There is no
new check id and no runtime reader yet. Once implemented, false leaves discovery, statements and witness
counts unchanged. `REBAC_ENABLED = False` returns before any reach preparation.

The mechanism is for concrete-actor model-row scopes: queryset filters and embeddings, concrete-subject
permission expressions, and the scoped model-row branches of `held()`, `held_many()` and `accessible()`.
Point checks, bulk point checks, subject lookups, `grants_all()`, tuple-only enumeration and non-row
candidates retain their paths. Row-dependent `SubjectIdentity` projections are also deferred, including
their named-subject branches. Those branches do have concrete actors; they are excluded to keep the whole
correlated projection on its existing operation and preparation path, not because they lack identities.
No public method or `CheckResult` state is added.

### Questions and probes

A question is `(target_type, target_name, fixed_id)` for a `PermArrow` through a valid `ConstBinding`.
`CompileProgram` discovers and keeps the distinct sorted questions per scoped permission root. Discovery
may be a superset of the questions reachable without passing an exclusion: `reachable()` can supply that
envelope. The compiler enforces the precise positions. There are no site paths or eligibility rules based
on how a node was reached, and no need to change the meaning of `inherited_targets()`.

Discovery follows named permissions, arrow targets and subject-set dispatch, including recursive and
tagged expressions, and is independent of the actor's answers. Invalid backings still raise at their
ordinary relation owner, including `rebac.E009`. Bare constant subject-set references can ask the same
fixed-target question in `_const_relation`, but their new reach lowering is **deferred**: the new rule
applies to arrows, where `target is not None`. Existing own/inherited handling of bare references stays.

Add one fixed-target predicate builder beside `Compiler.constant()`. It compiles the ordinary lower bound
at `At(target_type, Value(fixed_id), None, False)` with empty visits, using the root operation's prepared
verdicts and no reach choices. Its statement owner in `compile/read.py` gives it its own kept key, the
policy fence and `reads = (target_type,)`. `_constant_arm_statement(key, index)` cannot be that owner:
it indexes the top-level disjuncts and has no index for a nested or filtered question.

A filtered constant means `source_filters AND fixed_target_holds`. The probe asks only about the fixed
target. A no can eliminate the whole arm; a yes remains an answer in the map but cannot select this
filtered arm in a union. Do not feed its filters a fake empty source identity through `constant()`.
The executing statement retains the source filters whenever the arm remains.

An ordinary unfiltered, untagged top-level arrow with the same target compiles the same probe SQL and
ordered parameters, so existing and reach witnesses share its signature and raw Boolean answer. Equality
is tested on the actual signature, not inferred from the target tuple: a tagged source arm can add a
deadline condition in `_expression` and then has a different signature. Preserve that condition rather
than making different questions share an answer. Target predicates containing their own tags are compiled
normally by either builder.

Extend the existing `_constant_witnesses` / `PermissionEvaluator._constant_witness_batch` preparation.
All pending distinct signatures share one SELECT, one EXISTS per signature, through `_probe_root` and its
isolated statement owner. A signature includes SQL, ordered parameters, actor and database alias, with
backend identity in the evaluator. Equal questions at several schema locations need only one probe. Only
Booleans come back; no role ids, target ids or memberships are selected into Python. Existing profile and
caveat-verdict preparation remains existing work, not another fact query introduced by this mechanism.

### Keeping reach answers

Reach answers follow the **actor grant profile's keeping rule**, with live-backed targets fresh-only.
This is taken on the reviewer's recommendation. It replaces the first draft's own-witness retention rule.
Inside an evaluator scope with `operation.context is None`, a fresh answer decided in this preparation is
always usable, yes or no. No evaluator, a supplied caveat context (including `{}`), or a question not
prepared means unknown; unknown leaves the ordinary arm in place. A probe that cannot decide an eligible
question supplies no choice, never an invented negative.

A remembered answer is reusable only while:

- the policy and relationship generation are the ones under which it was decided;
- the operation asks for no explicit freshness;
- this thread has no uncommitted relationship writes on the aliases involved; and
- the target type is not live-backed (`live_backed_resource_types`).

Otherwise re-probe at this preparation. A live-backed target is always fresh-only, since an ordinary model
write can change it without advancing the relationship generation. An uncovered atomic or manual
transaction does not by itself prevent reuse; neither does expiration anywhere in the schema, including
inside the target. A fresh answer from uncommitted writes is usable for this preparation but is not kept
for reuse. A library relationship write invalidates remembered reach answers through the generation; a
fresh evaluator scope forgets them. Policy/deadline changes retain the existing policy selection and fence.

Extract the profile's freshness/generation/uncommitted-write keeping test into one helper in
`compile/read.py`, used by both `_actor_profile` and reach preparation. Keep the existing profile's actor
eligibility and single read alias unchanged; reach preparation supplies its involved aliases, including
the schema/check aliases where they are distinct. Use `uncommitted_relationship_writes`, with its existing
commit/rollback bookkeeping, rather than treating every open transaction as volatile. The live-target
restriction is additional to that shared test. No helper is implemented in the switch pass.

The existing own witness still follows `_backend_cache_key`; the 0018 inherited witness still retains its
advisory choices. Do not give a reach consumer priority that changes either rule. The batch shares raw
Boolean results and records the validity metadata needed by each consumer; each consumer applies its own
reuse rule. If one requires a new probe, its signature is executed once, and that fresh result can serve
the other consumers without merging their retention contracts. A cached positive own gate can still skip
pending questions made irrelevant by that gate. LRU eviction and unhashable signatures retain the existing
bounded-cache behavior, so one batch per preparation is not a promise to ask only once in an entire scope.

### Lowering, memoization and completeness

Both lowerings require `bound is Bound.LOWER` and `_negated == 0`. The first permits only a lower-bound
choice; the second follows the profile's conservative rule of leaving every excluded context alone,
including double subtraction, depth probes and convergence tests. `_holds` already separates bounds,
`_path(key, visits)`, `depth_possible` and `_negated > 0` in its memo. Every substitution test must depend
only on those memoized inputs and the compiler's fixed policy, shape and answer map. Do not add a rule
about an ancestor that `_path` deliberately forgets.

**No applies in `_const_relation`.** For an arrow with a pinned no, return false (or its planner bound
below) under the shared guard, including recursive interiors and tagged expressions. Do not exclude a
shape-TRUE permission from no lowering: a TRUE sibling absorbs false under the ordinary algebra. The
flattened recursive forms reach `_const_relation` through their base arms and can benefit from this rule.

**Yes applies only to union lowering in `_expression`.** A candidate must be an unfiltered constant arrow
whose target compiles in context exactly as in its probe: `_path(target_key, visits)` is empty, so no
relevant recursive component or alias cycle has already been entered. Its union must not be TRUE for the
actor's shape. Select a deterministic qualifying arm, keep its actual live predicate, and omit its union
siblings. Never replace the recheck by TRUE or discard an enclosing intersection or exclusion. The
flattened recursive forms keep the unions they assemble themselves; no new yes selection is added there.

Use `_find_constant_arms`'s meaning of a disjunct: open untagged same-type permissions named by a union,
while retaining `&` and `-` boundaries. Thus `alias + x`, where `alias = c + y`, can select `c`; `(c & y) + x`
cannot. Tags are not an eligibility ban: retain the selected arm's and enclosing expression's ordinary
tags, deadlines and fence, without flattening across a tag that `_union_arms` keeps intact. For example,
`(c + x) & y` can become `c & y`, and `(c + x) - y` can become `c - y`.

Decide the TRUE guard as `_find_constant_arms` does: use a separate ordinary compiler at the empty identity,
without a profile or choices, so exploratory id sets do not enter the statement. Memoize per policy and
actor shape where caveat verdicts are empty; retain the existing compiler-local treatment when verdicts
participate. This guard is for yes only. It preserves the ordinary `fk IS NOT NULL` treatment and dangling
foreign keys when a compound sibling makes the union TRUE for the actor's shape.

The ordinary relation owners still emit source filters, tuple caveats and expiry, content-type tests,
null checks, live target membership and separate subqueries for multi-valued paths. The no and yes rules
cannot bypass any of those conditions on a remaining arm. Correct, current no answers on identical
data/verdicts preserve the ordinary lower-bound result. A stale no can miss a new grant; a stale yes can
lose a fallback sibling after its role is revoked. Both can only narrow. On the excluded side that
reasoning reverses: making `B` smaller in `A - B` can admit rows, so it is left alone.

**Unresolved completeness conflict in F3/F5.** The ruled yes guards do not suffice for equality under true
target answers. `_policy` retains expired extend/loosen arms in the tagged tree, and `_expression` adds
their source deadline after compiling the target. Consider a live `viewer` arm plus an expired override
`admin->member`: the fixed admin target can answer yes now, yet selecting that arm rechecks false and
drops `viewer`. The union need not be shape-TRUE, and its target path can be empty. The policy fence does
not close a scope freshly prepared after that source deadline. This narrows safely, but loses rows with
fresh, correct answers and unchanged data. Separating probe signatures alone does not fix selection.

Before pass 5, the owner must resolve this conflict between the listed guards and the equality requirement.
The recommended additional condition is to select a source-tagged arm only when its own deadline guard
is implied by the policy fence; otherwise retain its union. This is a local, memo-compatible condition,
not a blanket exclusion of tagged subtrees, and it preserves the question map. It is a proposed amendment
beyond the rulings, not an implemented or accepted condition. The no-only release does not need it.

### Pinning and kept statements

Pin the answer map on `_Scope` as a new field beside `witness` and `inherited`. Leave `_Scope.operation`
unset on these concrete-actor paths: assigning it would disable statement keeping and bounded-identity
selection in `as_sql`. `_accessible_branches` prepares answers with its own branch operation, verdicts and
freshness flag, then passes the answers into `_Scope`. Rendering an already prepared scope probes nothing;
surfaces that already prepare a scope during outer compilation keep their isolated preparation boundary.

The new part of the scope statement key is exactly the sorted tuple
`(target_type, target_name, fixed_id, answer)` for every question the scoped permission can reach, with
unknowns omitted. Include known yes answers even when a filtered occurrence cannot use them. Hand exactly
that map to the compiler, which must never consult an answer outside it. There are no site paths, SQL
signatures or actor ids in this part of the key. The mechanism's mode stays out of `_Operation.shape` and
`unprofiled`, so it does not split existing discovery or inherited metadata caches.

An empty answer map uses today's template and cache entry. A nonempty map is keyed as specified even if
position guards leave some of its answers unused, or before lowering is implemented. Actors with the same
existing shape/profile and answer map share a template. Key separation preserves the chosen completeness
and predictable reuse; a wrong map applied only through the guarded lowerings would still narrow. The
template key must describe every answer the compiler can use.

The statement cache stays a 512-entry LRU with no new cache or larger limit. For `q` questions there are at
most `3^q` maps per existing shape/profile (yes, no, unknown), so more variants may reduce reuse. Witness
templates do not depend on their answers; caveat-bearing statements remain unkept. The actor, clock and
candidate ids retain their existing parameter binding, and the policy/deadline fence remains authoritative.

### The planner's bound

Under the lowering guard, a pinned no in `_const_relation` yields `_BOUND` on PostgreSQL when the source
is not a single object; other vendors and single-object checks receive `_FALSE`. Upper-bound and excluded
positions remain unchanged. These are `_left_out`'s position/vendor/object conditions,
without its `self.profile is not None` requirement. Profiles switched off, subject-set actors and actors
whose profiles exceed their bound need the same planning size. Do not run `_left_out`'s exploratory
unprofiled compile for a witnessed no: its question already identifies the constant arrow being folded.

Reuse `_BOUND`, `_PlannerBound`, `_bounded` and the existing Boolean folds. An absent constant could have
sized an id set as the whole table; keeping its false planning condition avoids the underestimated-grants
rescans measured in proposal 0019. Several bounds in a union remain one, and an all-bound target propagates
its bound without an empty target id set. A witness carries no reach choices and needs no new bound;
one-object predicates, upper bounds and excluded contexts receive no reach bound. No new handwritten SQL
or planning device is introduced. Measure the bound's cost rather than assuming the prototype's savings.

### Relation to 0018

Reach answers subsume many of the fixed-target questions used by inherited witnesses and add negative
folding under intersections, the granting side of exclusions and recursive interiors. They do not replace
0018's key-wide whole-target choice, retention rule or selective field-arrow inlining. Its discovery was
proved for positive untagged union references and single-valued field arrows; those are still the limits
of that mechanism. Multi-valued paths must retain separate source joins, and shape-TRUE targets can retain
their non-null-FK behavior without requiring a target row.

The new no lowering leaves relation owners in place rather than extending inherited inlining. The new yes
lowering retains its in-context recheck and applies the path and TRUE guards. Those guards protect
completeness and dangling-target behavior, without banning all tagged or recursive reach. Own and
inherited witness signatures can be shared when their questions match; their keeping rules do not converge.

## Verification

The switch pass runs only its named settings checks. The following permission tests and measurements are
requirements for later implementation passes, not completed evidence.

Add `tests/test_constant_arm_reach.py` with module-level `django_db(transaction=True)` and representative
`pg_delta` coverage, in both `denormalized` and `registry` storage. Use
`tests.mechanism_policies.application_shaped` and its fast/slow seed convention for on/off equality on
unchanged data. Cover reads, bounded reads, counts and embeddings, member/admin actors and profiles on/off;
assert that representative cases actually probe and lower an arm. Test the batch directly before surfaces
are wired, then pin that the answer-key pass changes no permission SQL before lowering lands.

**Forced-answer subset property.** In addition to true-answer equality, patch the batch to supply all-no,
all-yes, each single flip and random subsets of answers. Assert model-row and bounded result sets are
subsets of the ordinary live results and counts do not increase. Run this over `application_shaped` and a
new subtracting-style generator in `tests/mechanism_policies.py`: at least two fixed targets, a recursive
role with `includes`, a filtered constant in a granting position, questions on both sides of exclusions,
and double subtraction. The existing `test_actor_profiles.subtracting` has no constant arms; do not use
it unchanged as evidence for this mechanism.

**Named stale cases.** Prepare and pin the choice before changing the grant, then assert that the same
choice is consumed without a new probe:

- Granting-side no followed by a grant: the prepared read may stay narrower.
- Granting-side yes with a live sibling followed by a revoke: the live recheck prevents admission, even
  when the sibling would grant in an ordinary statement.
- Excluded-side no followed by a grant, such as `viewer - c`: the grant must still exclude the row.
- Excluded-side yes with a live sibling followed by a revoke, such as `viewer - (c + blocked)`: `blocked`
  must still exclude the row after `c` stops holding.

Use library writes and writes outside evaluator invalidation; test fresh preparations, fresh scopes,
commits and rollbacks. Assert both that stale map entries remain pinned and that excluded occurrences are
not lowered. A test that silently re-decides the choice has not tested this contract.

**Mutation evidence belongs in the lowering pass report.** Remove `_negated == 0`, run the focused cases,
and report the exact mutation, commands and number of failures before restoring it. Include placement
assertions under double subtraction: removing this guard alone need not break subset tests, because
`Bound.LOWER` still excludes odd negation and double subtraction is a granting position algebraically.
Also force lowering on an actually excluded operand (disable both position checks there) and record the
subset/stale-case failures. Do not claim an overgrant counterexample from the first mutation alone if the
remaining bound guard prevents one. No mutation is run in the inert-switch pass.

Other required cases:

- Fresh usable yes/no inside uncovered atomic and manual transactions; expiration on an unrelated relation
  and in the target; a time-expiring exclusion that makes a remembered no stale; no evaluator and supplied
  contexts; explicit freshness; policy change; uncommitted writes on involved aliases; commit/rollback;
  live-backed targets re-probed after a model write; the profile's shared keeping helper.
- Ordinary versus flattened recursive forms, a recursive target already entered and an alias-cycle
  revisit; tagged constants and unions with deadlines; untagged same-type union aliases; compound TRUE
  siblings with dangling FKs; filtered source rows that do and do not match; stored, attribute, generic
  and multi-valued relation traversal; invalid backing errors.
- True-answer equality for a fresh scope after an extend/loosen constant arm's source deadline, with
  another live granting sibling. This pins the unresolved F3/F5 completeness issue before yes can ship.
- One EXISTS per pending signature in one batch; sharing with own/inherited witnesses without changing
  their rules; LRU eviction; empty-map cache identity; different answer maps sharing only their proper
  templates; setting changes without shape splitting; `_Scope.operation` left unset; `accessible()`'s
  freshness flag; no reach work on deferred surfaces or with enforcement off.
- PostgreSQL bounds with profiles **off as well as on**, and a subject-set actor: no repeated empty target
  id sets or role closures after a no; one bound where required and none in one-object/probe/negative
  contexts. Check SQL and results under both parameter bindings; plans use the default binding.

Review statement-count pins individually. With the mechanism off none move. For warm policy preparation,
a small kept profile, non-live targets and no uncommitted writes, expected later on-path pins are:

| Case | Expected accounting |
|---|---|
| A new nested-only question | First data read: profile + batch + data, 3 instead of 2; repeats 1. With profiles off: 2 instead of 1 initially. |
| `test_own_and_distinct_inherited_witnesses_share_one_statement` | Preparation remains profile + one batch (2), even with additional distinct questions. |
| `test_a_member_of_another_role_has_the_witness_decide_the_constant_arms` | First/repeat remain 3/1; the negative inherited arm's SQL pin gains a folded on-path variant and its PostgreSQL bound. |
| `test_statement_counts`, administrator, plain, atomic or expiring | The existing inherited `[3, 1, 1]` remains when the signatures are already shared; reach does not impose own-witness positive refreshes. |
| `test_own_witness_statement_counts` | Own-positive refresh costs remain those of the existing own rule, not a new per-reach-arm SELECT. |
| `test_keys_whose_constant_arms_overlap_share_each_arms_witness` | Current equivalent signatures reuse one answer; the subsequent data read remains one statement. |
| Live targets or uncommitted relationship writes | One reach batch at each preparation that needs it; report existing profile/verdict costs separately. |

These are assertions to establish, not measured totals. Add the benchmark entry
`"reach": {"REBAC_CONSTANT_ARM_REACH": True}` to `tests/bench/run.py` in pass 4, with `all`
and smoke comparisons exercising it. Measure `today,reach,all` on fresh scopes in both layouts, with
member/admin actors, cold compilation and repeated reads. Record rows, probe/data statement counts, SQL,
planning/execution time and planner memory. Do not use unenforced `plain` as an equality baseline, infer
performance from the supplied prototype, or silently re-take the frozen scale manifest.

At the coordinator's phase gate, tier 1 and the applicable PostgreSQL delta cover later SQL changes.
Retain small fast seeds and mark tests over two seconds `slow`. The benchmark is outside the tiers;
tier 3 and the scale matrix are not change-loop work. A default-on decision requires scale evidence.

## Decisions for the owner

The following decisions are **taken on the reviewer's recommendation** for this proposal; its overall
Status remains proposed. The unresolved code-driven qualification below is separate from these rulings:

1. **F2 / judgement 3:** reach answers use the profile's keeping test plus fresh-only live targets.
   Extract one shared helper; leave own and inherited retention unchanged. This changes the initial brief.
2. **F3, F7, F10, F11:** no in `_const_relation`, including recursive interiors; guarded yes only in
   `_expression` unions, with the existing disjunct meaning and separate TRUE proof. Remove path-history
   and blanket tagged exclusions. The first draft overstated existing guards as unsafe; the requirement
   is compatibility with the memo key and the specified conservative positions.
3. **F4, F8:** key and hand over exactly the sorted question/answer map, omit unknowns, keep mode out of
   `_Operation.shape`, and pin answers in a new `_Scope` field with `operation` unset.
4. **F5, F6:** add the fixed-target builder, share equivalent actual signatures, and preserve the planner
   bound independently of a profile. Filtered positives and bare constant subject-set references are not
   new lowerings; the latter are explicitly deferred.
5. **F1:** add true-answer equality, forced-answer containment, named excluded-side stale cases, proof
   that choices stayed stale, transaction-level fixtures and reported mutation evidence.
6. **F9:** use the six passes below, with the key before lowering and no before optional yes.
7. **F12:** keep named branches of correlated projections deferred for scope/ownership reasons and amend
   the three architecture invariants below, distinguishing specified behavior from implementation.

Code qualifications to the review: `_expression` swaps the bound at each exclusion, so
`a - (b - c)` reaches `c` at LOWER while `_negated > 0`; F10's statement that this occurs only in
`depth_unknown` is incorrect. This also limits what a `_negated`-only mutation can prove. E016 rejects
negative dependencies **within** a recursive component, not every exclusion in a recursive permission:
`(owner - blocked) + parent->read` can have an external `blocked` dependency. F5's equal-target signature
claim needs the source-guard qualification described above. In addition, F3's listed yes guards leave
the fresh-answer equality conflict for expired source tags unresolved; the recommended additional
condition needs an owner ruling before pass 5. F7's policy/shape memo must retain the existing
verdict-empty condition, with compiler-local treatment otherwise. None of these authorizes altering
existing witnesses or relaxing the position guards.

## Build order

1. **Specification and switch.** Amend this proposal and `docs/ARCHITECTURE.md`; add the inert default and
   type in `src/rebac/conf.py`, with `tests/test_setting_types.py`, `tests/test_removed_settings.py` and
   `tests/test_unknown_settings.py`. The catalog row lands with the setting because a test requires exact
   agreement. No read changes.
2. **Questions and probes.** `src/rebac/compile/program.py` owns question discovery per root;
   `src/rebac/compile/predicate.py` owns the fixed-target builder beside `constant()`;
   `src/rebac/compile/read.py` and `src/rebac/evaluator.py` own preparation, the shared keeping helper and
   per-consumer answer reuse. Add direct batch/discovery tests in `tests/test_constant_arm_reach.py` and
   `tests/test_compile_program.py`, retaining existing witness/profile tests. Do not pin surface counts yet.
3. **Pinning and key, without lowering.** `src/rebac/compile/read.py` prepares answers on model-row
   surfaces, pins the new `_Scope` field and keys `_scope_statement` on the map. Pass the map to the
   compiler in `src/rebac/compile/predicate.py` without applying it. Test in
   `tests/test_constant_arm_reach.py` and `tests/test_enforcement_off.py`; retire the switch-pass inertness
   pin in `tests/test_removed_settings.py`. With the switch on permission SQL remains byte-identical;
   only preparation and the nonempty-map cache partition are new.
4. **Negative-answer lowering and the bound.** `src/rebac/compile/predicate.py` applies no in `_const_relation`.
   `tests/test_constant_arm_reach.py` and the new generator in `tests/mechanism_policies.py` establish
   forced-answer containment, excluded-side grants and placement; `tests/test_actor_profiles.py` retains
   the existing bound contract. Add PostgreSQL cases with profiles on/off and both parameter bindings,
   the benchmark entry in `tests/bench/run.py`, and report mutation evidence and measurements here.
5. **Yes lowering, conditional.** `src/rebac/compile/predicate.py` owns the guarded union selection;
   `src/rebac/compile/read.py` owns policy/shape memoization of the ordinary TRUE proof as needed.
   `tests/test_constant_arm_reach.py` covers aliases, revocation with live siblings on both sides of an
   exclusion, recursion-context guards, tags and dangling foreign keys; retain
   `tests/test_constant_arm_discovery.py` and `tests/test_inherited_witness_review.py`'s existing contracts.
   The yes lowering is built only if pass 4's measurements justify it, and a first release may ship no alone.
   Resolve the expired-source-tag equality conflict above before implementing this pass; do not silently
   accept fresh-answer narrowing or introduce an unruled eligibility condition.
6. **Measured results.** Update this proposal and `docs/ARCHITECTURE.md` to identify exactly what is
   implemented and measured, and add `CHANGELOG.md`'s **[Unreleased] / Added** entry for the experimental
   switch and narrowing contract. Do not claim an unbuilt yes path or revise old release entries.

The specification pass amends these exact pre-change sentences in `docs/ARCHITECTURE.md`:

- [Inline permission scopes](../ARCHITECTURE.md#inline-permission-scopes): “The one exception is a Boolean:
  inside an evaluator scope, building a scope decides whether the actor holds the permission's constant
  arms (below), which chooses the statement.” Extend the exception to specified fixed-target reach
  questions, while keeping all ids and memberships in the statement.
- [Kept statements and the policy fence](../ARCHITECTURE.md#kept-statements-and-the-policy-fence): “The key
  contains no ids, membership lists, row decisions or fact verdicts.” State the existing own/inherited
  choices and specified question/Boolean map, whose fixed ids are policy names, not fetched actor facts.
- [Switchable read mechanisms](../ARCHITECTURE.md#switchable-read-mechanisms): “None changes what a read
  returns: where a mechanism cannot read a policy exactly, it leaves the compiled statement in place.”
  Distinguish the reach mechanism's equality on unchanged data from permitted within-scope narrowing.

The same pass adds the settings row and closed-value classification and the mechanism's row/contract,
marked specified and not implemented. Later passes update **Operations**, **Actor grant profiles**,
**Per-request evaluator + Zookie freshness**, **Known limits**, and **Testing / The policy benchmark** as
the relevant behavior lands. Keep the existing test-tier policy. The changelog waits for pass 6.

## Known limits

- No cost guarantee: a wider first probe and more template variants can offset savings. Live-backed targets
  and this thread's uncommitted relationship writes require fresh probes at each preparation. The bound
  removes role closures but retains a conservative planning estimate.
- Correct answers can become stale between preparation and execution, so a scope may miss new grants or
  lose fallback siblings after revocation. A pinned map does not change at render after a write. Existing
  own/inherited behavior can also make reads order-dependent; this proposal does not converge those rules.
- Yes does not apply in flattened recursive unions, with entered target recursion/alias paths, to filtered
  constants or to shape-TRUE unions. Bare constant subject-set references and correlated subject
  projections remain deferred. No can still apply inside recursive and tagged granting expressions.
- The ruled yes guards alone also lose rows on a fresh answer when the selected arm's own source tag
  has expired. Its equality contract remains unresolved until the owner rules on the proposed condition.
- The probe and data statement need not see one database snapshot; permitted lowering only removes rows.
  `read_snapshot()` alone does not change PostgreSQL's isolation level.
- The 512-entry template cache still has no byte budget. SQLite statement-size limits and frozen
  PostgreSQL scale limitations remain; no new scale or release evidence is claimed here.

## Not in this proposal

New permission semantics, a new backend or schema form, a public witness API, cached authorizing answers,
actor impersonation, membership/id-set prefetches into Python, model-ownership fact reads, cross-type
enumeration, changes to three-state or point-check semantics, new raw SQL or database functions, a larger
cache, changing isolation, default-on rollout, or the work reserved for proposals 0022 through 0025.
The current pass changes only this specification, the architecture contract and an inert setting with its
settings tests; it implements no probe, keeping helper, scope choice or lowering.
