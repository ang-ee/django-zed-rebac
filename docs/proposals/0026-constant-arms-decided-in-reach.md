# 0026: Constant arms decided in reach

Status: **accepted**. Negative constant-arrow lowering and guarded yes selection are implemented behind
the experimental, default-off `REBAC_CONSTANT_ARM_REACH` setting. A selected yes retains its live recheck;
G5 requires its source deadline to be implied by the policy fence.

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

**Safety and completeness.** At the lower bound in a granting, non-negated position, replacing a constant
arm by false, or retaining an actual disjunct with its live recheck intact, is a subset of the ordinary
result whatever the answer is: correct, stale, rolled back or forced by a test. For yes selection this
also requires that the search never open a recursive alias (the ordinary compiler can replace it by a
flattened form that denies a row the opened arm admits) or a source-tagged alias reference (its deadline
is on the reference, not on the arm found behind it). With these guards, answers decide completeness
(rows lost), never admission. The keeping rule and statement key preserve the intended choice and
completeness; the position guard preserves this subset property under composition.

### Switch and surfaces

| Setting | Default | Type | Purpose |
|---|---|---|---|
| `REBAC_CONSTANT_ARM_REACH` | `False` | `bool` | Experimental. Decide fixed-target questions in granting reach and fold arrows answered no. Stale answers may narrow a read, never widen it. A qualifying yes selects its live arm in a union; every other yes leaves the union intact. |

The switch is declared in `rebac.conf` with `_bool(closed=False)` and is available through `app_settings`.
An invalid value means off and is reported by `rebac.E028`; the name is known to `rebac.W017`. There is no
new check id. False leaves discovery, statements and witness counts unchanged. `REBAC_ENABLED = False`
returns before any reach preparation.

The mechanism is for concrete-actor model-row scopes: queryset filters and embeddings, concrete-subject
permission expressions, and the scoped model-row branches of `held()`, `held_many()` and `accessible()`.
Point checks, bulk point checks, subject lookups, `grants_all()`, tuple-only enumeration and non-row
candidates retain their paths. Row-dependent `SubjectIdentity` projections are also deferred, including
their named-subject branches. Those branches do have concrete actors; they are excluded to keep the whole
correlated projection on its existing operation and preparation path, not because they lack identities.
No public method or `CheckResult` state is added.

[Proposal 0028](./0028-check-row-scope-first.md) adds the separate default-off
`REBAC_CHECK_ROW_SCOPE`: only when it is enabled may a concrete single check first ask this model-row
scope for its candidate, recovering through its ordinary point path on a miss. Reach alone still
does not change point checks; bulk and the other deferred paths above remain unchanged.

### Questions and probes

A question is `(target_type, target_name, fixed_id)` for a `PermArrow` through a valid `ConstBinding`.
`CompileProgram` discovers and keeps the distinct sorted questions per scoped permission root and decided
inherited constant arms. Discovery
never enters an exclusion's right operand, even under double subtraction. A question found in granting
reach can also occur in an excluded position, so the compiler still guards every occurrence. There are
no site paths or ancestor-dependent eligibility rules, and `inherited_targets()` is unchanged.

Discovery follows named permissions, arrow targets and subject-set dispatch, including recursive and
tagged expressions. After the own/inherited witness batch, a positive inherited choice restricts
the walk of that key to the actual expressions returned by `Compiler.constant_arms(key)`. These are what
`Compiler._holds` dispatches to `self.constant(key)` at lower bounds outside the convergence barrier
specified by [proposal 0027](./0027-actor-facts-under-even-exclusions.md). Questions inside
those arms' targets are still discovered. A descendant omitted on this path is not marked visited: when
another path reaches it without passing through the witnessed key, its ordinary expression is walked.
The memo includes the root and the decided keys with their arms, so a pruned answer cannot serve a
different set of choices. No query or second constant-arm recognizer is added to `CompileProgram`.

Only the inherited decisions actually carried by the scope count. Negative or unknown decisions leave
discovery unchanged. There is no separate usability or full-permission check: `_holds` compiles every
lower-bound occurrence of a witnessed key outside that barrier as its constant arms, at any negation
depth. Inside the barrier its full permission compiles even at LOWER, and reach answers cannot affect
that convergence input. It also compiles in full at UPPER or in compilers without the inherited choice,
such as ordinary probes and exploratory proofs. The exclusion discovery boundary above remains the
default; proposal 0027's optional mode follows polarity under exclusions. Use decisions returned
under the existing inherited keeping rule, including its advisory retention, rather than inspecting raw
cached answers or imposing a new freshness rule. When in doubt, keep the question. Invalid backings still raise at their
ordinary relation owner, including `rebac.E009`: during preparation when a target probe compiles the
backing, or at rendering when discovery skips an invalid source backing. Bare constant references can ask the same
fixed-target question in `_const_relation`, but their new reach lowering is **deferred**: the new rule
applies to arrows, where `target is not None`. Existing own/inherited handling of bare references stays.

`Compiler.constant_target()`, beside `Compiler.constant()`, compiles the ordinary lower bound
at `At(target_type, Value(fixed_id), None, False)` with empty visits, using the root operation's prepared
verdicts and no reach choices. Its statement owner in `compile/read.py` gives it its own kept key, the
policy fence and `reads = (target_type,)`. `_constant_arm_statement(key, index)` cannot be that owner:
it indexes the top-level disjuncts and has no index for a nested or filtered question.

A filtered constant means `source_filters AND fixed_target_holds`. The probe asks only about the fixed
target. A no can eliminate the whole arm; a yes remains an answer in the map and leaves the arm unchanged.
The probe does not feed source filters a fake empty source identity through `constant()`.
The executing statement retains the source filters whenever the arm remains.

An ordinary unfiltered, untagged top-level arrow with the same target compiles the same probe SQL and
ordered parameters, so existing and reach witnesses share its signature and raw Boolean answer. Equality
is tested on the actual signature, not inferred from the target tuple: a tagged source arm can add a
deadline condition in `_expression` and then has a different signature. Preserve that condition rather
than making different questions share an answer. Target predicates containing their own tags are compiled
normally by either builder.

The existing `_constant_witnesses` / `PermissionEvaluator._constant_witness_batch` owns preparation.
It first decides the own witness and the inherited witnesses decided with it, exactly as with the switch
off. A positive own witness prepares no reach probe, fresh or remembered, and pins an empty answer map.
Its key and data statement are the switch-off ones, and so is every issued statement, including
preparation, given the same evaluator contents: a reach answer remembered from an earlier read in the
scope can supply a current own answer, which issues fewer statements and returns the same rows.

Only when the own witness is not positive does preparation answer the reach questions, using the
positive inherited choices already returned by the first batch. `_constant_witnesses` supplies those
keys' actual constant arms; `scope_expression` pins the same positive keys on `_Scope`. Discovery moves
after that decision, but the order of SQL batches and all keeping/sharing rules stay unchanged. If
discovery finds nothing, no reach batch runs and no answers are pinned: the statements are the
setting-off statements. If only equivalent current witness signatures remain, they can supply the
answers without another statement; questions in retained constant targets can still need probes.

This addresses a supplied 0.41.2 measurement on a composed application policy (PostgreSQL 18): two
`read = parent->read` scopes for a role holder each issued a 1.8 KB data statement after an 81–88 KB reach
batch using 24–26 MiB of planner memory (26 questions, 20 yes). Total SQL per read was 24.5 KB off and
112.8 KB on. The positive inherited witness already omitted the parent's fallback arms; questions
confined to those arms could not affect the data statement. These are supplied measurements, not a
reproduction or a scale guarantee. The pruning is expected to remove that cause of overhead on the
composed policy; it has not been measured there after the change. A reach batch still runs when a
question left in the parent's constant arms needs a probe without a current matching witness answer:
an override tag on the arm can change its signature, a live-backed type requires a fresh probe, and a
library write in the scope can leave only an advisory inherited answer that reach cannot reuse.
Questions inside the constant arms that still compile are not skipped.

Pending distinct
signatures share a second SELECT, one EXISTS per signature, through `_probe_root` and its isolated
statement owner. A member with pending reach questions pays this extra statement. An equivalent current
witness answer can supply a reach answer under the existing reuse rules, so a second statement is needed
only for questions still pending. With no own or inherited witness to probe, reach is the only batch.
A signature includes SQL, ordered parameters, actor and database alias, with backend identity in the
evaluator. Equal questions at several schema locations need only one probe. Only Booleans come back;
no role ids, target ids or memberships are selected into Python. Existing profile and caveat-verdict
preparation remains existing work, not another fact query introduced by this mechanism.

### Keeping reach answers

Reach answers follow the **actor grant profile's keeping rule**, with live-backed targets fresh-only.
This is taken on the reviewer's recommendation. It replaces the first draft's own-witness retention rule.
Inside an evaluator scope with `operation.context is None`, a fresh answer decided in this preparation is
always usable, yes or no. No evaluator, a supplied caveat context (including `{}`), or a question not
prepared means unknown; unknown leaves the ordinary arm in place. A probe that cannot decide an eligible
question supplies no choice, never an invented negative. A target compiled to false without a database
probe stays unknown, preserving the ordinary compiler's and `_left_out`'s planner-bound decision.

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

`_profile_generations` in `compile/read.py` shares the freshness/generation/uncommitted-write keeping
test between `_actor_profile` and reach preparation. Profile actor eligibility and its single read alias
are unchanged; reach supplies its read, schema and check aliases. The helper uses
`uncommitted_relationship_writes` and its commit/rollback bookkeeping; an open transaction alone is not
volatile. Live targets have the additional fresh-only restriction.

The existing own witness still follows `_backend_cache_key`; the 0018 inherited witness still retains its
advisory choices. Do not give a reach consumer priority that changes either rule. The evaluator shares
raw Boolean results and records the validity metadata needed by each consumer; each consumer applies its
own reuse rule. A first-batch answer that cannot be kept (an inherited advisory answer, or an own
negative inside a transaction or under an expiring policy) cannot supply a current reach answer. The
same signature can therefore need a probe in each batch on the first read.
A positive own gate skips reach preparation entirely, whether that gate was just decided or remembered.
LRU eviction and unhashable signatures retain the existing bounded-cache behavior; neither batch promises
to ask only once in an entire scope.

The batch owner has only two production callers, both in `_constant_witnesses`: the first supplies no
reach positions, the second supplies reach retention for every position. Both deduplicate actual
signatures before calling it. The mixed-consumer grouping and its synthetic-only test were removed
after the yes path verified. Cross-batch answer sharing and each consumer's keeping rules remain.

### Lowering, memoization and completeness

The no lowering and yes selection both require
`bound is Bound.LOWER` and `_negated == 0`. The first permits only a lower-bound
choice; the second follows the profile's conservative rule of leaving every excluded context alone,
including double subtraction, depth probes and convergence tests. `_holds` already separates bounds,
`_path(key, visits)`, `depth_possible` and `_negated > 0` in its memo. Every substitution test must depend
only on those memoized inputs and the compiler's fixed policy, shape and answer map. Do not add a rule
about an ancestor that `_path` deliberately forgets.

**No applies in `_const_relation`.** An arrow with a pinned no returns false (or its planner bound
below) under the shared guard, including recursive interiors and tagged expressions. A shape-TRUE
permission is not excluded: a TRUE sibling absorbs false under the ordinary algebra. The
flattened recursive forms reach `_const_relation` through their base arms and can benefit from this rule.

**Yes selection applies in `_expression`'s unions.** A candidate must be an unfiltered, uncaveated
constant arrow with a pinned true answer that is not folded by the root's own negative witness.
`_path(target_key, visits)` must be empty, proving that no relevant recursive component or alias cycle
has already been entered. This proves recursion context only: the data compile also applies the
render-time profile, nested yes/no answers and the own fold. These agree with the probe only with
current facts. Alias expansion includes the aliases entered on the way to that disjunct; an alias
already cut at this identity is not opened. Neither are source-tagged alias references or recursive
aliases. In particular, `_flat_self_fk` can deny a row the opened arm admits, so opening such an alias
breaks the requirement that on be a subset of off.
The target must also reach no inherited witness choice: its probe uses the ordinary target, whereas
an advisory inherited positive can still select a revoked constant arm in the data statement. A fresh
target yes through a fallback then does not prove the selected recheck holds. Retain the union in this
case, including its sibling grants. This protects against a stale inherited choice; it is not needed
when the inherited choice is current and the data unchanged. The inherited keeping rule itself is
unchanged. Its union must not be TRUE for the actor's shape. Under G5, a source-tagged candidate is
selected only when its own deadline guard is
implied by the policy fence; otherwise retain its union. Select a deterministic qualifying arm, keep its
actual live predicate, and omit its union siblings. Never replace the recheck by TRUE or discard an
enclosing intersection or exclusion. The
flattened recursive forms keep the unions they assemble themselves; no new yes selection is added there.

Use `_find_constant_arms`'s meaning of a disjunct, restricted to nonrecursive aliases: open untagged
same-type permissions named by a union, while retaining `&` and `-` boundaries. Thus `alias + x`, where
`alias = c + y`, can select `c`; `(c & y) + x`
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
data/verdicts preserve the ordinary lower-bound result; qualifying true answers do too. A stale no can
miss a new grant. A stale yes can lose fallback siblings after revocation or expiry, until the scope
ends or a fresh preparation. Its selected arm still rechecks live membership. Both rules can
only narrow under these guards. On the excluded side that reasoning reverses:
making `B` smaller in `A - B` can admit rows, so it is left alone.

**G5 resolves the completeness conflict in F3/F5.** Without the source-deadline condition, the other
yes guards do not suffice for equality under true target answers. `_policy` retains expired extend/loosen arms in the tagged tree, and `_expression` adds
their source deadline after compiling the target. Consider a live `viewer` arm plus an expired override
`admin->member`: the fixed admin target can answer yes now, yet selecting that arm rechecks false and
drops `viewer`. The union need not be shape-TRUE, and its target path can be empty. The policy fence does
not close a scope freshly prepared after that source deadline. This narrows safely, but loses rows with
fresh, correct answers and unchanged data. Separating probe signatures alone does not fix selection.

The coordinator adopted the proposal's recommended condition in G5: select a source-tagged arm only
when its own deadline guard is implied by the policy fence; otherwise retain its union. An ahead fence
at or before that deadline proves the guard. An expired source arm has no such proof. The arm's guard
is still emitted, as are enclosing tags, intersections and exclusions. This local condition depends
only on the compiler's fixed policy/fence and does not add path-history inputs to memoization.

### Pinning and kept statements

The answer map is pinned on `_Scope` beside `witness` and `inherited`. `_Scope.operation` remains
unset on these concrete-actor paths, preserving statement keeping and bounded-identity selection in
`as_sql`. `_accessible_branches` prepares answers with its own branch operation, verdicts and
freshness flag, then passes the answers into `_Scope`. Rendering an already prepared scope probes nothing;
surfaces that already prepare a scope during outer compilation keep their isolated preparation boundary.

The new part of the scope statement key is exactly the sorted tuple
`(target_type, target_name, fixed_id, answer)` for every discovered question in granting reach, with
unknowns omitted. Known yes answers remain included whether or not an occurrence qualifies for selection. Exactly
that map is handed to the compiler, which consults no answer outside it. There are no site paths, SQL
signatures or actor ids in this part of the key. The mechanism's mode stays out of `_Operation.shape` and
`unprofiled`, so it does not split existing discovery or inherited metadata caches.

An empty answer map uses the ordinary template and cache entry. A positive own witness always has this
empty map and `_scope_statement` returns `_constant_statement(operation, key)` directly; there is no
separate `"constant"` scope-key partition. A nonempty map is keyed as specified even if
position or completeness guards leave some of its answers unused. Actors with the same
existing shape/profile and answer map share a template. Key separation preserves the chosen completeness
and predictable reuse; a wrong map applied only through the guarded lowerings would still narrow. The
template key must describe every answer the compiler can use.

The statement cache stays a 512-entry LRU with no new cache or larger limit. For `q` questions there are at
most `3^q` maps per existing shape/profile (yes, no, unknown), so more variants may reduce reuse.
Fixed-target probes occupy that same 512-entry cache. Witness templates do not depend on their answers;
caveat-bearing statements remain unkept. The actor, clock and candidate ids retain their existing
parameter binding, and the policy/deadline fence remains authoritative.

### The planner's bound

Under the lowering guard, a pinned no in `_const_relation` yields `_BOUND` on PostgreSQL when the source
is not a single object; other vendors and single-object checks receive `_FALSE`. Upper-bound and excluded
positions remain unchanged. These are `_left_out`'s position/vendor/object conditions,
without its `self.profile is not None` requirement. Profiles switched off, subject-set actors and actors
whose profiles exceed their bound need the same planning size. Do not run `_left_out`'s exploratory
unprofiled compile for a witnessed no: its question already identifies the constant arrow being folded.

The lowering reuses `_BOUND`, `_PlannerBound`, `_bounded` and the existing Boolean folds. An absent constant could have
sized an id set as the whole table; keeping its false planning condition avoids the underestimated-grants
rescans measured in proposal 0019. Several bounds in a union remain one, and an all-bound target propagates
its bound without an empty target id set. A witness carries no reach choices and needs no new bound;
one-object predicates, upper bounds and excluded contexts receive no reach bound. No new handwritten SQL
or planning device is introduced. A compile-time false probe stays unknown so the ordinary path decides
whether its arm needs a bound; reach does not add one just because a target is structurally false.

### Relation to 0018

Reach answers subsume many of the fixed-target questions used by inherited witnesses and add negative
folding under intersections, the granting side of exclusions and recursive interiors. They do not replace
0018's key-wide whole-target choice, retention rule or selective field-arrow inlining. Its discovery was
proved for positive untagged union references and single-valued field arrows; those are still the limits
of that mechanism. Multi-valued paths must retain separate source joins, and shape-TRUE targets can retain
their non-null-FK behavior without requiring a target row.

The no lowering leaves relation owners in place rather than extending inherited inlining. Yes selection
retains its in-context recheck and applies the path, TRUE and source-deadline guards. Those guards protect
completeness and dangling-target behavior, without banning all tagged or recursive reach. Own and
inherited witness signatures can be shared when their questions match; their keeping rules do not converge.

## Verification

The implemented no and yes paths are covered by `tests/test_constant_arm_reach.py`, with module-level
`django_db(transaction=True)` and `pg_delta`, in both `denormalized` and `registry` storage. The tests
exercise the real preparation batch and the map pinned on `_Scope`; no test-only preparation wrapper
remains. `application_shaped` and `subtracting_constants` supply fast seeds, with the remaining seeds
marked `slow`. Reads, bounded reads and counts must remain subsets for true, all-no, all-yes, single-flip
and random-subset maps; true answers preserve rows. The subtracting generator supplies two fixed targets,
recursive role inclusion, a filtered granting constant, exclusions on both sides and double subtraction.
The overgrant mutation evidence comes from this generator's member actor; `application_shaped` did not
produce a counterexample under that mutation.

Named cases assert pinned stale answers before and after a grant, including excluded occurrences,
commit/rollback, a writer outside library invalidation and a fresh evaluator after commit. Expiration
inside the target covers both a grant and an exclusion whose expiry makes a remembered no stale. Other
coverage includes explicit freshness, policy changes, live targets, supplied caveat context, no evaluator,
shared signatures, bounded retention, invalid backings (`rebac.E009`), embeddings and deferred surfaces.
PostgreSQL cases cover profiles on/off, subject-set actors, both parameter bindings, one bound per id set,
no target closure after a no, and no bound in probes or one-object/excluded/upper contexts. A target that
compiles to false without a probe stays unknown and preserves the ordinary SQL and bound decision.

The on-path count tests run with the setting off and on. Their existing off pins remain unchanged:

| Test | Assertion with reach on |
|---|---|
| `test_statement_counts` | With no own positive, administrator plain reads retain `[3, 1, 1]`; atomic/expiring reads move from `[3, 1, 1]` to `[4, 1, 1]` because a first-batch answer that cannot be kept cannot supply a current reach answer. Caveat preparation retains its existing cost. Member profiles that prove the target false add no probe. |
| `test_own_witness_statement_counts` | Own-positive refreshes retain their existing counts, including repeat probes under atomic/expiring policies. |
| `test_own_witness_precedes_pending_reach_questions` | Several questions, profiles on: administrator first/repeat counts are 3/1 with the switch off or on, and all SQL and parameters match. A member with pending reach questions reads 3/1 off and 4/1 on; profiles off subtracts one initial statement. Both false and unknown own answers pin the reach map. |
| `test_own_and_distinct_inherited_witnesses_share_one_statement` | The profile and own/inherited batch remain two statements; equivalent current answers supply reach without another probe. |
| `test_keys_whose_constant_arms_overlap_share_each_arms_witness` | Equal signatures share their answers; the subsequent post read remains one statement. |
| `test_a_member_of_another_role_has_the_witness_decide_the_constant_arms` | First/repeat remain 3/1; reach folds the negative inherited role arm, retaining PostgreSQL's bound. |

**No-rule mutation evidence, measured during its implementation.** Removing both `Bound.LOWER` and
`_negated == 0` guards produced 24 forced-answer subset failures and 4 stale-exclusion failures, admitting denied rows. Removing
only `_negated == 0` produced 2 failures, both double-subtraction placement cases. This first mutation
alone is not an overgrant counterexample: the remaining bound guard excludes odd negation. An independent
reviewer reproduced the result: 32 failures with both guards removed, including 4 placement failures,
and 2 with only the negation guard removed. All these cases pass with the guards in place. The mutations
were restored and are not part of the implementation.

**Yes-rule mutation evidence, measured in review-fix pass 3.1f.** Targeted SQLite runs, both storage
layouts: removing the recursive-alias refusal failed the nullable-column equality case twice, with
off `{2, 3}` and on `{1, 2, 3}`. Removing the tagged-alias refusal failed twice, with off `{1}` and
on `{1, 2}`. Removing only the negation guard failed both nested-intersection double-subtraction SQL
placement checks; this is not an overgrant counterexample. Accepting any known answer instead of only
true failed all four mixed-answer cases (one union and sibling unions, both layouts), losing grants.

Removing opened-alias path tracking alone passed both depth-limit cases: the new recursive-alias
refusal prevents that search from opening `alias`. Removing both guards failed twice, with off `{2}`
and on `{1, 2, 3}`. Thus this named case does not independently pin path tracking after the recursive-alias
fix. The reviewer's plugin was used read-only for these path, tag, negation and answer mutations;
the recursive-alias refusal was temporarily removed and restored byte-for-byte.

**Full guard sweep at the phase gate for this rule.** Each guard of the selection removed in memory, one
at a time, and this module's default tier run on SQLite in both storage layouts (450 tests pass
unmutated):

| Guard removed | Tests failed |
|---|---|
| The whole selection (control) | 46 |
| Lower bound only | 8 |
| Not under a negation | 2 |
| Both of the above | 10 |
| Target path empty | 6 |
| Inherited witness choices in the target's reach | 2 |
| Source deadline implied by the fence | 4 |
| Union not TRUE for the actor's shape | 6 |
| Unfiltered constant | 4 |
| Uncaveated constant | 2 |
| Source-tagged alias reference not opened | 2 |
| The answer is yes | 4 |
| Recursive alias not opened | 2 |
| Candidate not folded by an own negative witness | 2 |
| Opened aliases kept in the target path | 0; 4 with the recursive-alias refusal also removed |
| Alias already cut at this identity not reopened | 0 |
| Alias cycle already entered not reopened | 0 |

The last three are not pinned by a test of their own. Path tracking, and the half of the cut test
that compares the hop at which an alias was last seen, are redundant since the search refuses recursive
aliases: an opened alias in the target's reach sits on a cycle through the candidate's arrow, so it is
recursive and already refused. The alias-cycle half is argued unobservable: the arms of an alias already
cut appear in an enclosing expansion of the same node. They stay as defence.

**Coordinator's 0.41.0 phase-gate evidence.** Tier 1: 7,055 passed, 23 skipped and 43 expected
failures, with ruff, `mypy --strict` and pyright clean. Tier 2 on PostgreSQL 18: 2,991 passed under server
binding; client binding had 2,989 passed and 2 failures caused solely by changing server-cursor names.
The review fix compares Django's SELECT and parameters before psycopg assigns those names. These are the
coordinator's recorded wide runs, not a claim that this documentation pass reran either phase gate.

**Coordinator's phase-gate evidence for the yes rule.** Tier 1: 7,209 passed, 27 skipped and 43 expected
failures, with ruff, `mypy --strict` and pyright clean. Tier 2 on PostgreSQL 18: 3,149 passed under each
binding. Policy benchmark (`tests/bench`, policy `angee`, size small, `today` against `reach`): every cell
identical to 0.41.1 in SQL size, statement count and rows, because no benchmark actor holds a yes that is not
also a positive own witness. The gain is shown by this module's policies and must be measured on a composed
application policy. Tier 3 and the scale matrix were not run.

**Coordinator's 0.41.0 benchmark evidence.** The exported application policy in
[`tests/bench`](../../tests/bench/README.md), size `small`, PostgreSQL 18, median of 3, `today` against
`reach`: identical rows in every scenario, with no `DIFFERS` in the smoke comparison.

| Scenario, actor | SQL, today to reach | Wall time, today to reach | Statements, today to reach |
|---|---|---|---|
| inbox, heavy | 349.5 to 271.2 KB | 330 to 193 ms | 6 to 8 |
| selected, heavy | 905.5 to 678.4 KB | 638 to 484 ms | 14 to 19 |
| transcript, heavy | 384.0 to 299.5 KB | 220 to 196 ms | 8 to 10 |
| files, heavy | 190.6 to 143.1 KB | 136 to 85 ms | 4 to 4 |
| tasks, heavy | 141.5 to 122.8 KB | 84 to 64 ms | 5 to 6 |
| people, heavy | 137.2 to 116.7 KB | 66 to 58 ms | 5 to 5 |
| inbox, light | 190.4 to 191.9 KB | 123 to 121 ms | 4 to 7 |
| inbox, admin | 7.5 to 14.9 KB | 10 to 15 ms | 5 to 5 |
| point, heavy | 361.4 to 361.4 KB | unchanged | 8 to 8 |

The actor holding role memberships read 13–25% less SQL. An actor whose grant profile already folds the
arms gained nothing and paid the probe statements. The administrator paid about 7.4 KB more per scope,
because reach questions joined the batch beside the own witness. Point checks were unchanged in these
measurements; proposal 0028's later, separate switch changes eligible single checks only when on. On SQLite
these benchmark reads showed no reduction: the PostgreSQL saving came from arms the planner's bound had
kept in the statement. These are measurements of this policy and size, not a general performance promise.
Planner memory and the scale matrix were not measured.

**Supplied 0.41.0 measurement motivating the 0.41.1 order.** On a composed application policy with
PostgreSQL 18, a non-administrator's list statement fell from 94.5 to 45.5 KB, and its planner memory
from 112.5 to 60.2 MiB, with a 27–34 KB probe per scope. An administrator's data statements were unchanged,
but its witness statement grew from 14.4 KB and 5.7 MiB to 71–89 KB and 20–26 MiB per scope when reach
questions joined the own batch. This was much larger than the roughly 7 KB administrator overhead in
the library benchmark above. These are supplied measurements, not a rerun or a general cost guarantee.

The own-first order removes that administrator overhead: the positive own gate now prepares no reach
probe and uses the same key and, given the same evaluator contents, every statement of the switch-off
path. The multi-question regression
checks exact SQL and parameters for first and repeated queryset and `accessible()` reads, in both storage
layouts on SQLite and PostgreSQL, capturing before server-cursor names are added. With profiles on,
administrator first/repeat counts remain 3/1, while a member's pending questions move from the old combined
batch's 3/1 to 4/1. Own-negative and unknown cases retain their pinned maps. This ordering change does not
alter the forced-answer, placement or stale-answer tests, the keeping rules or negative lowering.

`reach` is in `MECHANISMS`, `all` and the `today,reach,all` smoke comparison. The benchmark is outside the
test tiers. The test-tier policy is unchanged; default-on adoption needs scale evidence. Yes-selection
coverage includes expired source tags under G5, stale yes after revocation or expiry, excluded positions, same-type
aliases, entered target recursion and alias cycles, flattened recursive unions, tagged deadlines,
compound shape-TRUE siblings and dangling foreign keys. The equality and forced-answer properties must
include changed statements, so this coverage cannot pass with selection disabled.

**Supplied 0.41.1 motivation for yes selection.** On a composed application policy with PostgreSQL 18,
seven of 161 models paid for reach answers but gained nothing for a role holder. Data SQL plus probes
rose, for example, from 24.5 to 112.8 KB, 307.9 to 376.8 KB, and 358.6 to 423.4 KB. A supplied prototype
with yes selection and live rechecks returned the same rows while reducing examples from 266.8 to
4.4 KB (planner memory 220 to 1.8 MiB), 165.2 to 9.9 KB, and 312.3 to 21.4 KB. For an actor without
those roles, an example fell from 75.5 to 45.3 KB beyond the no-only saving. These are supplied prototype
measurements, not measurements of this implementation or a performance promise; the benchmark was not
rerun for this pass. The test module records statement bytes, id-set counts and unchanged preparation
counts for a small policy with and without the fixed roles.

## Decisions for the owner

The following design decisions were taken on the reviewer's recommendation. The proposal is accepted
with both no lowering and guarded yes selection implemented; G5 adds the source-deadline condition:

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
claim needs the source-guard qualification described above. G5 resolves F3's fresh-answer equality
conflict for expired source tags by requiring the fence to imply the selected arm's deadline guard. F7's policy/shape memo must retain the existing
verdict-empty condition, with compiler-local treatment otherwise. None of these authorizes altering
existing witnesses or relaxing the position guards.

## Build order

Passes 1–5 are implemented. Pass 6 records the review fixes and evidence; the later own-first order
and G5 ruling refine preparation and yes selection respectively.
The original staged order was:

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
   G5 resolves the expired-source-tag conflict with the fence condition above. Correct current answers
   still require equality; a case without that proof retains its union.
6. **Measured results.** Update this proposal and `docs/ARCHITECTURE.md` to identify exactly what is
   implemented and measured, and add `CHANGELOG.md`'s **[Unreleased] / Added** entry for the experimental
   switch and narrowing contract. Do not claim an unbuilt yes path or revise old release entries.

The specification pass amended these pre-change sentences in `docs/ARCHITECTURE.md`:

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

The first pass registered and validated the setting while it was inert. This release documents the
implemented no and yes paths, evaluator retention, cache costs and measured limits. The existing
test-tier policy is unchanged.

## Known limits

- The second reach batch is not always necessary. When a permission has no own constant arms, or a
  first-batch answer cannot be kept, remaining reach questions could have been decided with the first batch;
  they cost one more statement on the first read instead. Not taken in 0.41.1. Discovery now depends on
  that batch's inherited decisions, so deciding reach questions with it would give up this pruning.
- No cost guarantee for a non-positive own witness with no positive inherited choice: pending reach
  questions cost a second batch, and
  probes and more template variants can offset savings. Actors whose profiles already remove the arms
  can gain nothing while paying for remaining questions. Live-backed targets and this thread's
  uncommitted writes require fresh probes at each preparation. A positive own witness has no reach cost.
  Positive inherited choices now omit questions confined to the fallback arms they discard. An empty
  pruned result pins no answers and costs no reach batch; retained constant targets can still need a
  batch when no equivalent current witness supplies their answers.
- Pruned questions are not probed or remembered by that read. A later read in the same scope that needs
  one pays its own probe unless another current answer supplies it.
- The library benchmark's planner memory and the scale matrix were not measured. The bound removes role
  closures but retains a conservative planning estimate. The 512-entry template cache has no byte budget;
  fixed-target probe templates share it with data statements. SQLite size limits and the existing PostgreSQL scale limits
  remain. The supplied composed-policy measurements cover 0.41.0 and 0.41.2, not a scale guarantee for
  this order or pruning.
- Review finding 6's positive-witness template duplication is removed: that witness now has no reach
  map and returns the existing constant statement. Its shared-refresh costs remain deferred: an
  own-only refresh drops reach metadata, and an own consumer holding an older preserved entry does
  not adopt a current reach answer. These can duplicate probes; their keeping rules are unchanged.
- Correct answers can become stale between preparation and execution. A no can miss a new grant, including
  one exposed by expiry of an exclusion inside its target. A pinned map does not change at render after
  a write. A stale yes can lose sibling grants after revocation or expiry, until the scope ends or a fresh
  preparation. Existing own/inherited behavior can also make reads order-dependent; their rules are unchanged.
- Yes selection leaves unions intact for filtered or caveated constants, inherited witness choices
  in the target's reach, entered target recursion or alias cycles, shape-TRUE unions, and source deadlines not implied by the policy fence. Flattened
  recursive forms retain their own unions; bare constant references and correlated subject projections
  remain deferred. These cases can still pay for answers that shorten no statement. No works inside
  recursive and tagged granting expressions.
- The selection search never opens source-tagged alias references or recursive aliases. Every negated
  context is left alone, including an even number of exclusions where selection would be sound.
- The TRUE proof compiles the whole union, so selection does not reduce compile time. The library
  benchmark has no actor whose yes is not also a positive own witness; it shows no change for this rule.
- Pre-existing `_flat_self_fk` defect, not fixed here: with a self foreign key to a nullable unique
  column, the flattened recursive form does not test the row's own base when its target column is NULL.
  For `parent` backed by that foreign key, `view = admin->member + parent->view` and
  `read = view + viewer`, an actor holding admin is denied the row with a NULL target column and no
  parent by a plain compile, although the policy grants it. A positive own witness inside an evaluator
  scope admits it, even with reach off. Refusing to open recursive aliases prevents yes selection from
  introducing another on/off discrepancy; it does not complete the ordinary flattened result.
- The probe and data statement need not see one database snapshot; permitted lowering only removes rows.
  `read_snapshot()` alone does not change PostgreSQL's isolation level.

## Not in this proposal

New permission semantics, a new backend or schema form, a public witness API, cached authorizing answers,
actor impersonation, membership/id-set prefetches into Python, model-ownership fact reads, cross-type
enumeration, changes to three-state or point-check semantics, new raw SQL or database functions, a larger
cache, changing isolation, default-on rollout, or the work reserved for proposals 0022 through 0025.
This release implements discovery, probes, answer retention and pinning, the keyed scope map,
guarded no lowering and guarded yes selection. Neither is an authorizing shortcut.
