# 0026: Constant arms decided in reach

Status: **proposed**. Documentation only; no implementation or verification results are claimed here.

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
prototype measurements, not results reproduced by this proposal, and not a performance promise for the
narrower contract below. In particular, the planner's bound must survive the implementation.

The change belongs to the existing compiler and witness batch. It reads additional Boolean questions about
fixed objects, then chooses a smaller lower-bound statement which still authorizes from its own database
snapshot. It does not resolve role ids, memberships or arrow targets into Python.

## Contract

### Switch and surfaces

Proposed settings-catalog row:

| Setting | Default | Type | Purpose |
|---|---|---|---|
| `REBAC_CONSTANT_ARM_REACH` | `False` | `bool` | Experimental. Inside an evaluator scope, decide eligible constant arrows throughout a compiled scope's granting reach in the existing witness batch. Negative answers fold those arms; positive answers retain their live recheck and select their local union branch. Stale choices may narrow a read, never widen it. |

Read it through `app_settings`. Add it to `rebac.conf`'s defaults and typed catalog with
`_bool(closed=False)`: an invalid value means off and is reported by the existing `rebac.E028` check. It
becomes a known name for `rebac.W017`; no new check id is needed. When unset or false, discovery, statements,
witness counts and existing own/inherited behavior stay as they are. `REBAC_ENABLED = False` continues to
return before permission preparation and issues no new probe.

The new choices apply to concrete-actor model-row scopes: queryset filters and their embeddings,
concrete-subject permission expressions, and the scoped model-row branches of `held()`, `held_many()` and
`accessible()`. The last currently prepares only an own witness in `_accessible_branches`; it must explicitly
join this preparation, not acquire database work in `_Scope.as_sql`. Reuse that branch's operation,
verdicts, policy and explicit-freshness flag. Row-dependent `SubjectIdentity` projections, including their
named-subject branches, have no one actor to probe and keep their current statements. Point checks, bulk
point checks, subject lookups, `grants_all()`, tuple-only enumeration and non-row candidates keep their
current paths. No new `CheckResult` state or public method is introduced.

### Which occurrences can be decided

An eligible occurrence is a `PermArrow` through a valid `ConstBinding`, in a granting position of the
permission being scoped. Traverse both operands of `+` and `&`, and the left operand of `-`; follow named
permissions, arrow targets and subject-set dispatch as the ordinary compiler does. Following a stored,
attribute-backed, generic or multi-valued field relation is allowed for this discovery: the containing
relation's predicate remains in charge of which objects it reaches. The new mechanism does not inherit a
grant across the relation itself.

No substitution is allowed anywhere under the right operand of an exclusion, even under a second
exclusion. The requirement is `bound is Bound.LOWER` **and** `Compiler._negated == 0`, not merely an even
number of subtractions. Depth-uncertainty and recursive convergence probes are also excluded. A node used
both positively and negatively must retain separate compilation contexts; a positive occurrence must not
alter the negative one through the memo.

Discovery is metadata derived with the policy in `CompileProgram` and the existing predicate discovery
owner. `reachable()` is a useful envelope, not this analysis: it loses occurrence paths and polarity;
the dependency graph's `negative` flag records net polarity, while this contract excludes every nested
negative context. `inherited_targets()` is also insufficient because it intentionally stops at `&`, `-`
and every arrow except a single-valued field arrow. Keep its existing meaning for 0018. Represent new sites
by deterministic declaration/expression paths within a policy, not by a set of target keys alone.

The first implementation has these boundaries:

- Do not discover or substitute inside a tagged override subtree, or carry a choice across its boundary.
  `_union_arms` deliberately preserves those boundaries. The ordinary compiler retains tags, deadlines and
  fences. An untagged constant's target may still contain overrides, evaluated by its ordinary predicate.
- Do not discover through a recursive component or an alias cycle. A site reached elsewhere must not be
  substituted when the same expression is revisited inside such a path. A fixed target can itself have a
  recursive permission, such as `role#effective_member` following `includes`: probe and recheck that whole
  target with the ordinary compiler and its ordinary bound, without discovering further sites inside its
  cycle. This retains the useful role-closure case. A question may not reset a recursion already entered on
  the path; the path/visit checks of `_holds`, `_path` and `_node` remain authoritative.
- Preserve a permission whose ordinary lower bound is compile-time TRUE for the actor's shape. In
  particular, do not turn its field-arrow treatment from `fk IS NOT NULL` into membership in a target table.
  Dangling foreign keys must retain the ordinary result, as in 0018. Already constant TRUE/FALSE expressions
  need no probe; ordinary profile folds and their bounds remain ordinary folds.
- Invalid backings still raise `SchemaError` at their relation owner, including `rebac.E009`. An unknown
  optimization answer is not a way to hide a configuration error.

Unlike `constant_arms()` today, new discovery can find an arrow in an intersection, the granting side of an
exclusion, or a permission with no other disjunct. Keep `constant_arms()`'s existing result for its current
callers: it describes all-row disjuncts, and `_constant_statement` relies on that promise. Extend its
discovery owner with a distinct reach mode/metadata result; do not turn a conjunction operand into an
all-row permission witness. Bare constant relation references retain their existing own/inherited handling;
the new reach questions are arrows, as specified here.

### Questions and their answers

Each question asks whether the ordinary **lower bound** of the arrow's target holds at its fixed object for
this actor. Compile it through the existing constant-statement owners and the policy fence, without any
of the new choices applied to the probe itself. Reuse the operation's prepared caveat verdicts and existing
profile behavior. Discovery must not build a second evaluator or another permission interpreter.

A filtered constant is `source_filters AND fixed_target_holds`. Probe **only** `fixed_target_holds`; a no
can eliminate the whole arm. A yes says nothing about which source rows match, so it is unknown for the
new substitution and the entire filtered arm remains. In particular, do not run today's
`Compiler.constant()` against a fake empty source identity with those filters: failure to find that source
row is not the fixed-target question. `_const_relation` owns the separation of target and source filter.
Only the target's types enter this question's cacheability test; none of the source filter's column values
is decided ahead of the statement.

Extend `_constant_witnesses`, `_constant_arm_statement` and `PermissionEvaluator._constant_witness_batch`
to carry the new individual questions alongside own and inherited witnesses. The signature remains
Django-produced SQL, ordered parameters, actor and database alias, with backend identity in the evaluator.
Equal signatures share one answer even across different sites or permissions. Preserve the per-signature
answers instead of reducing them all to the permission-wide `any(arms)` result.

All pending distinct signatures for one preparation share **one SELECT with one EXISTS per signature**,
using `_probe_root` and the existing isolated statement owner. SQL compilation can build several templates;
that is not several executed probes. No additional fact query is introduced, and no id is selected into
Python by this mechanism. Existing profile and caveat-verdict preparation remain separate existing work.
An already usable positive own witness may skip pending reach probes because its all-row gate makes them
irrelevant, as it skips inherited probes today.

New reach consumers use the **own-witness** rules, not 0018's advisory retention. For each question, `kept`
is the tuple of `_backend_cache_key` values for all target types it reads, or `None` when any is unavailable
or the operation requests explicit freshness. The current entry has the same non-`None` `kept` value.

| Situation | Answer used for the new choice |
|---|---|
| No evaluator, or `operation.context is not None` (including `{}`) | Unknown; issue no witness. |
| Unsupported occurrence or compile-time shape | No new choice; compile as today. |
| Current cached true, without `recheck` | Yes, except that a filtered constant still makes no substitution. |
| Current cached false | No. |
| Cached answer with a different, available generation key | Re-decide it in the pending batch; do not use the old answer as current. |
| Cached true where `kept` is unavailable, or a positive requiring `recheck` | Re-decide; a fresh true is yes, a fresh false is unknown while `kept` is unavailable. |
| Cached false where `kept` is unavailable | Unknown, without another probe; the complete ordinary arm remains. |
| No entry | Decide once: true gives yes; false gives no only with an available `kept`, otherwise unknown. |

The cache key is unavailable under the current `LocalBackend._cache_generation` rules: any relevant
connection is in an atomic block or manual transaction not covered by `snapshot.covers(alias)`; the schema
snapshot is not cacheable or has no published revision (apart from a manual schema); a target type belongs
to `live_backed_resource_types`; or **any relation in the schema** declares expiration. Relevant connections
include the routed check alias, schema alias and explicit operation alias. A library relationship write
breaks a read snapshot's standing and changes the relationship generation; override/schema invalidation
uses the existing generations and fence. A read snapshot changes transaction eligibility only: it does not
lift the live-type or expiration rules, and `covers()` does not promise repeatable-read isolation.

Thus transactions, live backings and expiration do not unconditionally mean unknown: the existing own
witness still returns a freshly probed positive there. Nor does a changed generation necessarily mean
unknown: a cacheable question is re-decided. Keeping those distinctions is required to follow today's
rules without relaxing them. A no means that the lower bound did not hold, not a new definitive
`NO_PERMISSION` result about an undecidable caveat or recursion.

Inherited-only signatures retain their advisory behavior. When a signature serves both a new reach
consumer and an inherited consumer, use the own-witness rules to obtain the shared answer; do not mark it
advisory merely because it is not a primary own arm. This can refresh the entry that an inherited consumer
would otherwise retain, just as an own read of that target does now. The setting's on-path counts and
within-scope read order must document that effect. The evaluator's existing LRU bound and unhashable-key
fallback remain: neither the first probe nor its reuse is an unbounded once-per-scope guarantee.

### Lowering and staleness

Pin the applicable answers when building the scope. `_Scope.as_sql` consumes them without preparing more
witnesses. Existing surfaces which construct a scope during outer SQL compilation keep their existing
isolated preparation boundary; rendering an already prepared scope does not probe again.

- **No:** compile that occurrence as false at the lower bound, using the ordinary Boolean algebra and the
  planner-bound rule below. Do not alter upper bounds or negative contexts.
- **Yes:** retain that arrow's full live predicate as its own recheck, and omit other arms of the local
  untagged union in which it is a disjunct. Select a deterministic positive arm if several qualify. Never
  replace it with TRUE, discard a containing intersection/exclusion, or treat a parent relation as proved.
- **Unknown:** apply no new substitution. The ordinary compiler and existing mechanisms decide the arm.

For an unfiltered constant `c`, a yes can change `(c + x) & y` to `c & y`, and `(c + x) - y` to `c - y`.
It cannot change `(c & x) + y` to `c`: both `x` and `y` remain. Without a surrounding union a positive
constant simply keeps its recheck. Named references retain their Boolean boundaries; a nested answer is
not a witness that the enclosing permission holds on every object.

At execution, let `C` be the ordinary live arm and `R` the other arms of its union. A remembered no replaces
`C` by false, so the new arm is a subset of `C` even after a grant makes it true. A remembered yes chooses
`C` in place of `C OR R`; after revocation, `C` fails in the executing statement and may lose rows that
`R` would still grant. It cannot admit a row outside the ordinary union. Intersection, union, existential
relation traversal and the left of exclusion preserve this subset relation, provided all their other
conditions and the compiler's path bounds remain in place. On unchanged data and verdicts the choices are
equivalent to the ordinary lower bound.

The excluded side is deliberately untouched. Replacing `B` by a smaller `B'` in `A - B` makes a larger
answer possible, and selecting a stale positive recheck inside `B` has the same problem. Even double
negations remain excluded, following `_negated`, rather than adding another polarity algebra.

Source filters, tuple caveats and expiry, generic content types, null checks, and live target membership
are still emitted by `_field_relation`, `_stored_relation`, `_attribute_relation` and `_const_relation`.
Multi-valued paths retain their separate subqueries and same-call filters. A remembered Boolean is never
authority to bypass one of those conditions. A prepared scope keeps its choices after a write; a fresh
scope build applies the generation rules above. A fresh evaluator scope forgets them. After a concurrent
change the required property is containment in the ordinary live lower bound, not equality with an older
cached or prepared read.

### Kept statements and the planner's bound

Keep a deterministic tuple of applicable site/answer choices in `_scope_statement`'s key, beside its
current fold flag, inherited set and candidate slot count. Normalize unknown to no substitution. Include
the mechanism mode in `_Operation.begin`/`shape` where it affects templates and discovery; the off path
retains its current shape. `_Scope` carries the same tuple it was prepared with, including for
`accessible()`'s model-row branch. Object identity may address AST nodes inside a compiler, as `_folded`
does today; it must not identify sites across kept statements.

Actors sharing the existing actor shape/profile and the same choices can share a template. Actors with
different answers cannot reuse each other's lowered SQL. Fixed ids already declared by the policy remain
policy parameters; actor ids and clocks are still bound values. There is no actor-id list or membership
list in the new key. Witness templates must not depend on their own answers. Caveat-bearing statements
remain unkept, and the revision/deadline fence is unchanged.

The statement cache is still a 512-entry LRU. More answer combinations mean more variants and potentially
less reuse; this is no longer just the own constant-only/full/folded alternatives plus an inherited set.
Do not add a new cache or raise its limit. A setting change must not reuse a template compiled for different
choices, including when the same evaluator is open.

**A nested no retains proposal 0019's planner bound when it sizes an id set on PostgreSQL.** The old constant
branch could admit the whole type; deleting its planning size can turn a shared id set into repeated scans
under an underestimated grant count. Reuse `_BOUND`, `_PlannerBound`, `_bounded` and the ordinary Boolean
folds. Extend `_left_out`'s reason for retaining a bound to include a witnessed nested no: today it only
recognizes absence caused by an actor profile, and today's own `fold` returns `_FALSE` before that owner.
The answer remains logically false; the existing non-foldable condition preserves the estimate.

Keep a bound only where the ordinary statement would have that arm and it sizes an id set. Keep none in a
witness, a one-object predicate, a negative context or on other vendors. Several bounds in a union remain
one; an all-bound target propagates a bound through its containing relation without building an empty id
set. Preserve current own-fold behavior rather than quietly changing the default mechanism. The new path
must not bypass an existing profile bound, add one for an ordinary impossible arm, or invent handwritten
SQL to express another planning device. A positive recheck already retains its live constant predicate.

### Relation to 0018

The new mechanism covers the constant-arrow part of many inherited witnesses and adds nested negatives,
conjunction operands and granting exclusion operands. It does not replace 0018's whole-target choice or
its field-arrow inlining. Keep those owners, their ordinary TRUE/FALSE handling and their off-path
revocation contract. Share their Boolean signatures, not a second cache of role facts.

0018's accepted proof and implementation stop at positive untagged union references and single-valued
field arrows: a key-wide positive set chooses a target's constant recheck, and `_field_relation` can inline
that selective target while retaining live membership. Other paths were outside that proof. The existing
code also explains a concrete boundary: a multi-valued path cannot share an inlined source join with
another arm, and a shape-TRUE target need not have a live row. Neither the proposal nor the code establishes
that every other kind of relation is intrinsically unsafe for an occurrence-local narrowing.

Those reasons still restrict inherited inlining; do not extend `inherited_targets()` to every reachable key.
The new broader discovery is safe only because the local arrow is narrowed inside the existing relation
owner, with its joins and membership left intact. Tagged and recursive interiors and shape-TRUE targets
remain outside the new substitution for the reasons above. This is narrower than deciding every constant
at every depth without qualification.

## Verification

No tests, benchmark, lint or type checks run for this documentation pass. The implementation adds:

- **An on/off equivalence module, `tests/test_constant_arm_reach.py`.** Use
  `tests.mechanism_policies.application_shaped` and its `seeds` convention in both `denormalized` and
  `registry` storage. Compare model-row reads, bounded ids, counts, embeddings and relevant actions for
  member and administrator actors in separate fresh evaluator scopes. Exercise profiles on and off; do
  not let the profile erase every interesting role arm. Assert that representative seeds actually record
  new yes/no choices and change the statement, as well as returning equal rows. The existing generator
  includes nested exclusions and intersections; its filtered constant is on a denial path, so add focused
  granting-filter cases rather than claiming the generator alone covers them.
- **Focused semantic cases.** A constant-only permission; the same named permission on both sides of an
  exclusion and under double subtraction; a positive constant under a conjunction; filtered target-no
  and target-yes with matching and nonmatching source rows; multi-valued, stored, attribute and generic
  traversal; nullable and dangling targets whose ordinary predicate is TRUE; tagged overrides and their
  deadlines; recursive role `includes` targets and a constant inside a recursive component. Pin both the
  reduction and every stated fallback. Preserve `SchemaError` for invalid backings.
- **Revocation between answer and read.** Prepare a scope while a role grants, revoke the role, then
  execute it. Test library writes and writes that do not invalidate this evaluator's generation, in both
  layouts, with another union arm present. Assert that the optimized read admits no row denied by the
  live ordinary statement, allowing lost fallback grants. Test stale no followed by a grant, newly built
  scopes after invalidation, and exact results in a fresh evaluator scope. Keep a point check's existing
  freshness behavior independent of the new choices.
- **Cache rules and ownership.** No evaluator; `{}` and nonempty context; atomic and manual transactions;
  a covering read snapshot and a write that breaks it; every relevant alias; live target backings;
  expiration declared on an unrelated relation; explicit freshness on enumeration; policy replacement;
  LRU eviction; a signature shared between an own, inherited and nested consumer. Check one batch of
  EXISTS probes, signature deduplication, pinned rendering with no new probe, and cache separation for
  different answer tuples and settings. Retain discovery reuse across profiles of the same actor shape.
- **Planner and surface cases.** On PostgreSQL, a nested witnessed no keeps one bound where required,
  with no target closure or empty target id set; witnesses and one-object questions keep none. Check
  compiled statements under both parameter bindings. Verify the setting has no effect on correlated
  subject projections, tuple-only branches and unenforced deployments. Include a representative
  `pg_delta` case for the new SQL and the snapshot rules.

Statement-count pins are reviewed individually; the switch off changes **none**. With policy preparation
warm and a cacheable, small profile, the expected changes with the switch on are:

| Case / existing pin | Expected on-path accounting |
|---|---|
| A new nested-only question, previously outside own and inherited discovery | First data read grows from profile + data (2) to profile + witness batch + data (3); repeats stay at 1. With profiles off the first read grows from 1 to 2. |
| `test_own_and_distinct_inherited_witnesses_share_one_statement` | Preparation stays at 2 (profile + batch), regardless of the number of additional pending signatures; repeated current questions cost 0. |
| `test_a_member_of_another_role_has_the_witness_decide_the_constant_arms` | First/repeat stay 3/1; the shared role question is already asked. The SQL pin that the folder's negative constant remains must gain an on-path expectation in which it is folded, with the PostgreSQL bound where needed. |
| `test_statement_counts` in `test_inherited_witness_review.py`, administrator, plain case | Counts stay `[3, 1, 1]` when the same signatures are reused. |
| That inherited count pin, administrator, atomic or expiring case, with a shared new reach consumer | The strict consumer requires a fresh positive each time: `[3, 1, 1]` becomes `[3, 2, 2]`. Pure inherited-only signatures keep their current counts. |
| `test_own_witness_statement_counts` | Existing own-positive refresh costs remain; no additional SELECT per nested arm. A cached positive own gate still skips pending nested probes. |
| `test_keys_whose_constant_arms_overlap_share_each_arms_witness` | A read whose applicable signatures are already current still costs its data statement alone; witness-entry pins count distinct signatures, not sites. |

These are proposed assertions, not measured totals for every fixture. Profile overflow, uncommitted writes
and caveat-verdict preparation have their existing separate costs. Extend the negative-inherited grant
case with an actor whose profile holds a different role, so the new negative witness is actually obtained:
its prepared statement may now stay narrower after a grant. Keep the existing default-off assertion.

Add `"reach": {"REBAC_CONSTANT_ARM_REACH": True}` to `tests/bench/run.py`'s `MECHANISMS`, and include it in
`all` and the smoke comparisons. Compare `today,reach,all` in fresh scopes; do not use `plain` as an
authorization-equivalence baseline. Record rows, witness statements, total SQL, planning/execution time
and planner memory, separating probe cost from the data statement. Use both layouts and member/admin
actors, and include cold compilation and repeated reads. Do not infer a guarantee from the supplied
32.8 KB/44 MiB result or silently replace the frozen scale manifest.

Implementation verification follows the repository's test tiers at the coordinator's phase gate: tier 1
once, and tier 2 because this changes SQL, under both PostgreSQL parameter bindings. Keep representative
fast seeds; mark cases over two seconds `slow`. The policy benchmark is outside the tiers. Tier 3 and the
scale matrix are not change-loop work and were not run here; any later proposal to enable this by default
needs the scale evidence, including proposal 0019's underestimated-grants case, before that decision.

## Decisions for the owner

The following departures from the brief require explicit acceptance; they are not hidden implementation
details:

1. **Reach is not today's `constant_arms`.** That method only returns unfiltered all-row disjuncts, needs
   another arm, and excludes shape-TRUE permissions. `reachable()` loses the context needed for safe
   substitution. Keep those existing contracts and add occurrence metadata in their existing owners.
   New lowering must check `_negated`; neither the current own-fold check in `_expression` nor the
   inherited substitution in `_holds` is a sufficient guard for the broader traversal as written.
2. **Filtered constants need a different question.** The current witness cannot decide one globally.
   Probe only the fixed target and use a negative; a positive never removes the source filters or siblings.
3. **Every depth is narrowed.** Tagged subtrees, recursive/alias-cycle interiors and shape-TRUE targets
   retain the ordinary path. A recursive role closure is still eligible as a whole fixed-target question.
   Supporting occurrence-dependent remaining recursion budgets is deferred.
4. **Unknown is not a blanket cacheability test.** Today's own witness returns a fresh yes even when a
   decision cannot be kept, and re-probes changed cacheable generations. A cached unkeepable no becomes
   unknown. Preserve those rules, the snapshot exception, and expiration's whole-schema restriction.
5. **One batch is not one eternal answer per scope.** Writes, positive refreshes and LRU eviction can ask
   again. Own positives can skip pending probes. The evaluator already keeps per-signature answers, but
   the read wrapper aggregates them per key and marks every non-primary inherited signature advisory.
   New questions need strict consumers and a priority when sharing with an inherited consumer.
6. **A positive selects only its local union.** A yes on an intersection operand does not prove the whole
   permission. Keep the recheck, enclosing gates and every relation owner's membership/filter semantics;
   retain 0018's single-valued restriction for its existing inlining.
7. **The statement key must grow.** A single `fold: Key | None` and positive inherited set cannot encode
   these choices. Add pinned site/answer tuples and mode separation, with more variants in the same
   bounded cache; do not key by actor ids or Python AST addresses.
8. **False needs its planning size at nested id sets.** Literal reuse of today's own `_FALSE` fold would
   bypass `_left_out`, which is profile-specific. Generalize the reason for the existing planner bound;
   accept that this may reduce the prototype's savings.
9. **This is a scoped-read mechanism.** It does not run at every `Compiler` call. The model branch of
   `accessible()` needs explicit integration; row-dependent subjects and the other excluded surfaces
   retain current behavior. Broader integration would be another pass and contract.
10. **Experimental does not mean exact after writes.** The switchable-mechanisms section currently says
    they do not change results. This mechanism promises equality on unchanged data and possible narrowing
    within a scope after change, like the existing witnesses. That section must state the distinction.

### Build order

Keep the changes in existing owners; add no runtime module, registry or alternate evaluator. The smallest
sequence that keeps metadata, answer preparation, statement selection and evidence independently reviewable
is:

1. **Discovery and the catalog.** `src/rebac/compile/program.py`, the discovery parts of
   `src/rebac/compile/predicate.py`, `src/rebac/conf.py`, `tests/test_compile_program.py`,
   `tests/test_constant_arm_discovery.py`, `tests/test_setting_types.py`, and `tests/test_unknown_settings.py`.
   Derive deterministic occurrence metadata and its boundaries; register the off-by-default switch.
   Add the architecture specification first. The switch activates no new read until pass 3.
2. **Individual witness preparation.** `src/rebac/compile/read.py`, `src/rebac/evaluator.py`,
   `tests/test_constant_arms.py`, `tests/test_inherited_witness.py`, and `tests/test_read_snapshot.py`.
   Extend the existing batch to return per-question answers, filtered-target probes and strict/advisory
   consumer handling. Pin cache rules and statement counts without yet applying reach choices to scopes.
3. **Scope selection and its cache identity.** `src/rebac/compile/predicate.py` and
   `src/rebac/compile/read.py`, with `tests/test_constant_arm_reach.py`, `tests/test_actor_profiles.py`,
   `tests/test_constant_arms.py` and `tests/test_inherited_witness_review.py`. Wire `_Scope` preparation,
   including model enumeration; implement guarded no/yes lowering, the bound and the matching statement
   key together. These cannot land separately: a lowered statement under the old key could be reused for
   different answers. Add the revocation, exclusion and surface cases before enabling the switch's path.
4. **Mechanism comparisons and documentation.** Complete the randomized on/off module using
   `tests/mechanism_policies.py` as input; change `tests/bench/run.py` and
   `tests/test_enforcement_off.py`. Amend the documentation below and record measured counts/costs when
   the coordinator runs the designated checks and benchmark. No blanket re-taking of SQL/count pins and
   no scale-manifest edit is authorized by this proposal.

The code passes must amend `docs/ARCHITECTURE.md`: **Settings catalog** (row and closed-value list),
**Inline permission scopes** (eligible questions, filtering, preparation, staleness and relationship to
inherited witnesses), **Kept statements and the policy fence** (answer tuples and variant pressure),
**Actor grant profiles** (the shared planner bound), **Switchable read mechanisms** (switch and narrowing
contract), **Operations** (model-row surfaces), **Known limits**, **Per-request evaluator + Zookie
freshness** (strict/advisory sharing), and **Testing / The policy benchmark / Test tiers** (the new
comparison module and its fast/slow/pg-delta allocation, without changing tier policy).
Add an **Added** entry under `CHANGELOG.md`'s **[Unreleased]**, naming the experimental switch, its
default-off behavior and its possible within-scope narrowing. Do not revise past release entries.
Neither file is changed by this documentation pass.

## Known limits

- No guarantee that every composed policy becomes cheaper. A wider first probe, more template variants and
  a retained planner bound can offset the saved closures. Fresh positives in uncovered transactions or
  schemas with expiration cost probes on repeated reads.
- Discovery stops at the specified tagged and cyclic boundaries. A role's closure still runs in a witness
  and, for yes, in the live recheck. This is not an actor-membership materialization.
- A scope may miss new grants or lose alternative grants after revocation until rebuilt or refreshed under
  the cache rules. A library write can refresh a new strict consumer while an inherited-only advisory
  choice persists. Do not promise read-order independence or equality between already prepared scopes.
- The fixed-target probe and the data statement need not see the same snapshot. Only their subset/recheck
  relationship makes this safe; `read_snapshot()` alone does not change PostgreSQL's isolation level.
- The template cache still has 512 entries and no byte budget; SQLite statement-size limits and the frozen
  PostgreSQL scale limitations remain. This proposal claims no new gate results or savings on those cases.

## Not in this proposal

New permission semantics, a new backend, a new schema form, a public witness API, actor impersonation,
cached grant authority, a role-membership/id-set prefetch, Python reads of model ownership columns,
cross-type permission enumeration, changes to point-check or three-state semantics, new raw SQL or database
functions, a larger cache, changing transaction isolation, default-on rollout, or implementing the work
reserved for proposals 0022 through 0025. No code, architecture catalog, changelog or test is changed in
this pass.
