# 0027: Actor facts under even exclusions

Status: **implemented, unreleased**. Build contract for the default-off `REBAC_EVEN_EXCLUSION_FACTS` mechanism, amended
to reviews 07 and 09 and the coordinator's rulings. Review 07 ran an in-memory prototype against
0.41.2; review 09 exercised the uncommitted build. Their results below are review evidence, not
measurements of a released implementation or of the composed application policy after this change.
The convergence correction gates own and inherited witnesses with either setting.

## Problem

A composed application policy requires every evidence link of a result to be readable:

```zed
// On the result; evidence is a multi-valued relation.
permission read = target_read - evidence->hidden
// On an evidence link; record_read is a union of fifteen arrows to other types' read.
permission hidden = (authenticated + anonymous) - record_read
```

The supplied measurement, on 0.41.1 and PostgreSQL 18 with `REBAC_CONSTANT_ARM_REACH` on, is 487.7 KB
of SQL and 298 MiB of planner memory for an ordinary member. About 480 KB belongs to the excluded side.
The same `record_read` in the evidence's granting read is 87 KB. These are measurements supplied with
the brief, not reproduced here, and not a forecast of the saving from this proposal.

The universal condition is expressed by two exclusions: no evidence link may be unreadable. Narrowing
`record_read` makes more links unreadable and can only hide more results. It must not be rewritten as
"some evidence link is readable". An empty set of links satisfies the universal condition.

The present compiler suppresses the profile and reach choices whenever `Compiler._negated` is nonzero.
That misses the positive polarity beneath two right operands. Two qualifications matter:

- It is not true that the compiler uses **none** of the actor's facts under every exclusion. Own-negative
  folds and positive inherited witnesses already use `Bound.LOWER` alone, including beneath two exclusions.
- `Bound.LOWER` is not globally equivalent to an even `_negated` count, nor is it alone sufficient to
  authorize a new approximation inside a convergence calculation. The inventory and counterexample below
  require the narrow convergence barrier below.

## Contract

For concrete-actor model-row reads, add uses of the existing profile and reach facts in ordinary
lower-bound compilation beneath exclusions. With current facts and unchanged data/verdicts, on must
return exactly the rows returned by off. With stale or deliberately forced facts, on may lose rows and
must never admit a row off denies. Both comparisons keep the existing own/inherited choices and all
other mechanism settings fixed, and supply the same facts wherever both modes already consume them.
Only newly eligible occurrences differ. Both modes include the convergence correction specified below.
The baseline is that corrected setting-off compiler, including its incomplete results;
semantic equivalence to an ideal policy evaluator is not permission to return an extra row.

In LOWER-root row reads, no advisory fact may change an upper-bound flattened convergence input.
The legacy profile branch remains available in UPPER point roots; those roots never authorize.
Outside that correction, unknown facts, ineligible yes arms,
odd-polarity occurrences in a lower-root read, and unsupported surfaces retain the ordinary path.

### Switch and surfaces

| Setting | Default | Type | Purpose |
|---|---|---|---|
| `REBAC_EVEN_EXCLUSION_FACTS` | `False` | `bool` | Experimental extension of profile and reach lowering to ordinary lower-bound positions under exclusions, with the barriers in this proposal. |

Use a new switch under proposal 0020. `REBAC_ACTOR_PROFILES` is default-on and changing it would change
existing deployments. `REBAC_CONSTANT_ARM_REACH` controls a different fact acquisition mechanism and
must remain independently measurable. The new switch enables neither profiles nor reach preparation:
profile use still needs a supplied profile; reach use still needs `REBAC_CONSTANT_ARM_REACH` and a known
answer. With reach off, the new switch can still help the profile. With both fact sources unavailable,
it makes no additional decision. Witness acquisition and keeping do not change; witness use inside
convergence is corrected independently of the switch.

Declare it through `src/rebac/conf.py`'s `_DEFAULTS` and `_TYPES`, with `_bool(closed=False)`: invalid
means off and `rebac.E028`, and the declared name is known to `rebac.W017`. No new check ID or public API.
Off preserves current discovery, preparation counts, statement keys and SQL/parameters except where
the convergence correction gates an own or inherited witness. The profile's legacy branch,
including inside an UPPER point root, is unchanged; point-check statements and counts are preserved.
Enforcement off
returns before this work, as it does for reach today.

The surfaces are proposal 0026's concrete-actor model-row scopes: queryset scopes and embeddings,
concrete permission expressions, and model-row branches of `held`, `held_many` and `accessible`.
Point/bulk-point checks, depth diagnostics, subject lookup, `grants_all`, tuple-only enumeration and
correlated `SubjectIdentity` projections keep their current paths. Do not turn this on in every compiler
created by `_Operation.compiler`; preparation probes and other consumers share that factory.

### Inventory of `_negated`

All direct accesses in production are in `src/rebac/compile/predicate.py`. Line numbers below describe
the inspected 0.41.2 source; the function names identify the owners.

| Site | Current use | Meaning and required treatment |
|---|---|---|
| `Compiler.__init__` (458) | Initializes zero; its comment describes enclosing negations. | State for the legacy refusal of facts. It is neither a reliable logical depth nor exclusively an exactness flag. Retain its old behavior for the off path. |
| `depth_unknown` (743, 748) | Increments around both `_holds(UPPER, depth_possible=False)` and `_holds(LOWER, depth_possible=False)`. | Diagnostic, **not** one enclosing policy exclusion for both operands. Preserve the increment. No new barrier: its point compilers never receive the mode. |
| `_flat_self_tuple` (1450, 1454) | Increments around `known = base_at(...)` in its upper-bound convergence test. | Preserve the increment. The entire UPPER attempt with `depth_possible` needs the convergence barrier, including its seed and closure. |
| `_anti_expression` (1737, 1741) | Increments around `_negation`, then restores in `finally`. | Usually entry to a policy RHS, but also a repeated wrapper for De Morgan's disjuncts. It carries no independent polarity proof. Preserve this legacy behavior; do not use its numerical parity. |
| `_holds` (764) | Memoizes `self._negated > 0`. | Distinguishes compiles with legacy profile/reach suppression. It does not record logical parity. Add the new barrier state to the memo as specified below. |
| `_expression`, union selection (1546) | Requires LOWER and zero before considering a reach yes. | Conservative position guard. Permit the additional lower-bound use only outside the new barriers; retain every other 0026 guard. |
| `_const_relation` (1983) | Requires LOWER and zero before folding a reach no. | Same position guard, for an arrow only. Extend under the same rule. |
| `_left_out` (2052) | Refuses the profile's planner marker when nonzero. | Legacy placement restriction, not a logical negation of the marker. The method already receives `bound`; allow the additional placement only for LOWER outside barriers. |
| `_stored_relation`, `absent` (2179) | Profile omission is allowed only at zero. | Legacy position guard; it currently has **no LOWER test**. Keep the old branch; additional uses must be LOWER outside barriers. |

The indirect site is `_negation`: after `_union_arms` splits a union, it calls `_anti_expression` for
each arm **at the same bound**. For `A - (B + C)` the counter can be two at B and C although there is
only one logical exclusion. No other production file reads or writes this counter. Existing reach
placement tests inspect it; the build must update their assertions for the new switch rather than
reinterpret those counts as parity.

### Where `Bound` alternates, and where the claim fails

`Bound.opposite()` is the enum's swap. The policy traversal swaps at exactly
`Compiler._expression`'s `expr.op == "-"` branch: it compiles the left with `bound` and passes
`bound.opposite()` to `_anti_expression` for the right. The latter already receives the operand's bound;
neither it nor `_negation` swaps it again. De Morgan splitting preserves that bound. Union, intersection,
same-type references and the relation owners preserve it; `_subject_rows` passes it to the target's
`_holds`. Tuple caveats in `_live_q` receive it too. Moving an identity into a subquery does not swap it.

For an ordinary traversal rooted in LOWER, induction therefore gives LOWER at even and UPPER at odd
numbers of logical right-operand edges. `+` and `&` preserve the induction, as does existential traversal
over a multi-valued relation. Here logical depth follows the policy, including across named permissions
and arrows; it does not count SQL `NOT EXISTS` nodes or `_anti_expression` calls.

**The unrestricted claim in the brief is false.** Its exceptions are:

1. `holds(..., Bound.UPPER)` is a supported entry. In an upper-root traversal, LOWER occurs at odd logical
   depth. `_point_statement` explicitly builds both roots. Its upper result can deny or report uncertainty,
   never authorize; this proposal does not change that surface.
2. `_stored_relation.absent` and `_left_out` currently apply at zero counter even when their argument is
   UPPER. A `Compiler` with a profile can demonstrate this at an upper root. They are not currently
   LOWER-only fact sites. Preserve that legacy branch; this proposal adds no upper-bound use.
3. `depth_unknown` explicitly requests **both** bounds under the same increment. Its result is
   `NOT upper_without_depth OR lower_without_depth`. This is a diagnostic, not the policy's polarity.
4. `_flat_self_tuple`'s `known` inherits UPPER from `base_at`; `_not_converged` later negates it without a
   call to `Bound.opposite()`. The closure/frontier calculation has other negative dependencies too.
   `_flat_self_path` also tests convergence with `exclude(...)` and never increments `_negated` there.
5. `constant()` explicitly compiles arms at LOWER with empty visits; `constant_target()` starts a new
   LOWER root. `_find_constant_arms` and the yes rule's TRUE proof use separate ordinary LOWER compilers.
   These are fresh proof roots, not continuations whose depth can be inferred from an outer policy.
6. Even in ordinary traversal, an even **counter** is insufficient: De Morgan gives an even counter in
   the odd-polarity example above. Conversely the counter's diagnostic increment can make it odd in a
   LOWER compile. Replacing `== 0` with `% 2 == 0` is expressly rejected.

The narrower rule is: extend only a LOWER compile reached from an authorizing LOWER scope,
and suppress every advisory fact inside that row read's convergence barrier. The enum carries the required polarity through
ordinary expressions; the separate barrier carries information the enum cannot represent.
The data owners supply the new mode only to LOWER-root scopes. `holds` asserts that a mode-on compiler
is never asked for an UPPER root. Ordinary point compilers still support both roots.

### Sites without a bound argument

The four profile/reach decision sites above already receive `bound`; none needs to guess it. `_holds`
and the own-fold test in `_expression` receive it as well. The following nearby owners do not:

| Owner in `predicate.py` | Decision |
|---|---|
| `_bounded(at)` | Only returns `_FALSE` for a statement constant or the `_BOUND` sentinel otherwise. Its callers must establish eligibility. Do not move the new guard here; doing so would require passing `bound` and context from `_const_relation`, `_field_relation`, `_attribute_relation` and `_stored_relation`. |
| `_not_converged(edges, closure, known)` | Consumes already compiled inputs. Passing a bound here would be too late to protect their construction. Place the barrier around their producer. |
| `constant`, `constant_target` | Explicit LOWER entry points. `constant()` is selected by `_holds` only at LOWER, or used as a stand-alone witness. Keep these contracts; do not make a witness authorize an upper operand. |
| `_find_constant_arms`, `_decidable_set` | Ordinary proof and schema-only classification respectively. Neither should acquire a polarity-dependent fact rule. |
| `_not`, `_and`, `_or`, `_one_bound`, `_union`, `_ids` and membership helpers | Combine or render predicates already decided by their owners; they have no advisory fact to consult. Do not infer polarity from a Q or from generated SQL. |

`CompileProgram.constant_questions` in `src/rebac/compile/program.py` also has no bound: discovery needs
an explicit policy polarity, described below. `_constant_witnesses` in `src/rebac/compile/read.py` prepares
root questions, not occurrence-level decisions, and needs the discovery mode, not a SQL bound.

### The facts, separately

| Fact | Current owner and behavior | Additional behavior with this switch |
|---|---|---|
| Grant profile | `_stored_relation.absent` omits a plain-subject alternative, or a stored subject set proven by `_decidable_set`, when both its exact key and `(PROFILE_ANY, relation)` are absent. Wildcards, arrow groups and undecidable/backed subject sets are retained. | Permit those same omissions at eligible LOWER occurrences under exclusions. A profile is permission to omit, never to grant. Do not expand the classes of alternatives it can omit. |
| Reach no | `_const_relation` replaces a known-false arrow by false, or its PostgreSQL planner marker, including a filtered constant. | Permit it in eligible LOWER occurrences. Bare const relation references remain deferred; unknown remains ordinary. |
| Reach yes | `_expression` selects one live disjunct, never TRUE. | Permit the search at eligible LOWER unions. Preserve exact-true answers, fixed/unfiltered/uncaveated backing, unfolded candidate, target-path proof, inherited-choice refusal, source-deadline/fence implication and shape-TRUE guard. Never open source-tagged or recursive aliases or cross retained tag, `&` or `-` boundaries. |
| Own negative | `_scope_statement` supplies `fold=key`; `_expression` returns false for that node identity at LOWER. | Suppress `_folded` inside convergence in both modes. Preserve its other behavior and the own-folded-candidate guard on yes selection. |
| Own positive | `_scope_statement` returns `_constant_statement`, a live root gate; no reach questions are prepared. | No expansion or new cost. It is a root choice, not a new positive answer attached to each excluded permission. |
| Inherited positive | `_holds` selects `self.constant(key)` at LOWER for a witnessed key. `_field_relation` also chooses its inline form on the bound alone. | Suppress that substitution inside convergence in both modes, correcting released behavior. Outside convergence it still applies at every LOWER occurrence, whatever `_negated` is. Discovery and keeping are unchanged. The field inline decision changes statement shape, not authorization. |
| Inherited negative | Preparation does not pass it as a fold; the ordinary target remains. | Unchanged. |
| Planner marker | `_left_out`, `_bounded`, `_BOUND` and the connective/membership algebra retain a planning estimate for an omitted constant arm. | Allow the existing marker where an additional lower-bound omission qualifies. It supplies no actor fact and never holds. No new marker on an odd/UPPER occurrence, point/probe or other vendor. |

`CompileProgram.inherited_targets` currently stops at intersections, exclusions, tags and recursion.
`constant_arms` only follows disjuncts. Neither discovery is expanded by this proposal. In particular,
do not start probing an inherited witness just because a permission is beneath two exclusions.

### The narrow convergence barrier

`depth_unknown` keeps its existing diagnostic inputs, `depth_possible=False` and legacy increment.
Its only production caller is `_point_statement`; point compilers never get the new mode. No new
barrier is added there. The mode-on UPPER-root assertion makes that surface restriction explicit.

For convergence, guarding only `_flat_self_tuple`'s `known` is insufficient. The seed, closure and
frontier participate in a non-monotone test: "one more hop reaches anything new". An enlarged seed can
remove the frontier and switch off the all-candidates upper-bound fallback.

The reviewer executed this counterexample in both storage layouts:

- At depth limit 1, take stored parent edges `1 -> 2` and `2 -> 3`, and an isolated row 4.
- Let `p = base + parent->p`, `base = authenticated - r`, and the outer read be `authenticated - p`.
  Let `r = x + z`, with x granting rows 1 and 2 and z granting row 4. Thus base holds at row 3 among
  these four rows. An actor profile falsely missing x leaves z present.
- In the ordinary UPPER compile of p, `_flat_self_tuple` seeds the closure with `{2}`. Edge `1 -> 2`
  witnesses non-convergence and p's upper fallback includes row 4. The outer read denies row 4.
- If the new rule narrows r to `{4}` inside that UPPER base, base enlarges to include 1 and 2. The seed
  becomes `{1, 2}`; there is no edge beyond it. The upper fallback disappears, p's point and closure
  both exclude row 4, and the outer read now admits it. The r occurrence was LOWER, but on is wider.
- Keeping only `known` unmodified cannot rescue this example: the enlarged closure has no candidate
  beyond it for `_not_converged` to test. `_flat_self_path`'s `reaching(inherits).exclude(known)` has the
  same structural risk. A fact use at LOWER does not prove the convergence-containing result monotone.

Two further executed cases use `r = fadmin->member + z`, where the constant is filtered to rows 1 and 2
and a stale no hides it, and `r = ((admin->member + x) & w) + z`, where revoked admin has a stale yes,
x and w grant rows 1 and 2, and z grants row 4. In each case off returns no rows; without the barrier,
on admits row 4. The narrow barrier blocks all three fact kinds.

Raise `_converging` around only `_flat_self_tuple` and `_flat_self_path` attempts in `_node` when
`bound is Bound.UPPER and depth_possible`, covering seeds, base predicates, closure and frontier.
Restore it in `finally`, including when an attempt declines. These forms use a non-monotone convergence
test. Every LOWER flat form is monotone in its base: seeds, closures and `_finite_path` only propagate
membership. `_flat_self_fk` is also monotone at UPPER: its `inherits | deep_path__isnull=False` fallback
does not test convergence. It and `_flat_self_userset` do not need a barrier. Ordinary bounded unrolling
after flat attempts decline remains eligible.

The whole-flat barrier is rejected: a review analogue of the evidence rule grew from 20,459 to 25,566
SQLite SQL bytes with it, while the narrow barrier produced 6,617 bytes with equal rows. The motivating
recursive target reaches its parent through a two-hop field path, hence `_flat_self_path`, at LOWER;
its bases and recursive role hierarchies must receive facts just as in a granting read. These are
synthetic review measurements, not a performance claim for the composed policy.

The same barrier corrects a released witness defect. With `fread = fviewer + admin->member`,
`base = x - folder->fread`, `q = base + sparent->q` and
`read = folder->fread + (authenticated - q)`, depth limit 1 and stored edges 1→2→3, rows 1 and 2
have a viewable folder, rows 3 and 4 do not, and x grants 1–3. After admin is revoked, a stale positive
inherited witness empties `fread` in the convergence base. Unmodified 0.41.2 returns `{4}` instead of
the ordinary `{1, 2}`. Suppress `witnessed` in `_holds` and `_folded` in `_expression` inside the barrier
in both modes. This fixes on-subset-of-off relative to the ordinary depth-cut read, even though the
extra row in the reviewed example is allowed by an ideal unbounded policy evaluator. It gets its own
Fixed changelog entry. This supersedes 0026's unconditional lower-bound witnessed-key substitution.

`_converging` is the single nesting state for every advisory fact in this calculation; `_negated`
retains its legacy meaning. Conceptually:

```text
outside = _converging == 0
additional = even_exclusion_facts AND bound is LOWER AND outside
profile omission / profile marker: old eligibility OR additional
reach no / reach yes: outside AND bound is LOWER AND (_negated == 0 OR even_exclusion_facts)
own fold / inherited witness: outside AND existing lower-bound eligibility
```

The old profile eligibility is exactly `not self._negated`, with the other profile checks retained.
It includes its upper-root behavior even inside convergence; no new upper use is introduced.
In a LOWER-root read, a convergence form is at UPPER under `_anti_expression`, so `_negated` is
already nonzero and the legacy profile branch cannot fire. An UPPER point root may use that branch:
it only denies or proceeds to depth diagnostics, never authorizes. Review 09 found that gating this
branch needlessly changed a denied point check from one statement to two. The correction restores
0.41.2's placement. Retain the existing `_negated` increments in the diagnostic owners and in
`_anti_expression`. With the mode off, only own/inherited witness gating inside convergence changes.
Reach sites keep their LOWER and convergence guards; point compilers carry no reach answers.
Ordinary proof compilers (`_find_constant_arms`,
the TRUE proof, `_left_out`'s unprofiled compiler) and preparation probes have the new mode disabled.
No temporary mutation of `self.profile`, `answers` or `witnessed`, and no new context or registry outside
the existing compiler owners, is needed.

### Staleness and composition

Write R' for the narrowed compiled result of R with a stale fact, so R' is a subset of R. This is a
comparison of the actual predicates at that occurrence, with all the yes guards retained. It does not
replace the counterexample above by an idealized recursive result.

| Fact | Why R' can be smaller, never larger |
|---|---|
| Stale no | A newly granted arm is still replaced by false. A no can become stale after a grant, rollback of an exclusion, or expiry of an exclusion in its target. |
| Stale yes | The selected actual disjunct rechecks its target. After revocation or expiry it can fail while omitted siblings would grant. It can deny until the scope ends or a fresh preparation; it is never an authorizing cached TRUE. |
| Stale profile | A newly held relation kind can still be omitted. A remembered present kind merely compiles its live tuples, caveats and expiry, so it cannot grant a revoked membership. Artificially adding profile keys also grants nothing by itself. |

For a lower-root read outside barriers, the set laws are:

| Logical RHS depth of R | Expression | Effect of substituting R' for R |
|---|---|---|
| 1 | `A - R` | Can enlarge the result. Do not use a narrowing fact here. |
| 2 | `A - (U - R)` | `U - R'` is larger, so the outer result is smaller or equal. Each of the three stale facts may deny, never grant. |
| 3 | `A - (U - (V - R))` | Can enlarge the result. No additional fact use at R; its occurrence is UPPER. |
| 4 | `A - (U - (V - (W - R)))` | Four reversals restore monotonicity. Each stale fact may only deny. |

For example, if A, U, V and W all contain a row and R contains it but R' does not, dropping R loses
the row at depths 2 and 4; at depths 1 and 3 it would wrongly add the row. Odd occurrences must remain
unchanged even when the same question or profile key is usable elsewhere in the statement.

Union and intersection are monotone in each operand. In
`A - (U - ((R + S) & T))`, substituting R' still only denies. Likewise
`A - ((U + S) - (V & (W - R)))` puts R at depth 3 and must not prune it. Adding another right-operand
exclusion around R gives depth 4 and restores the ordinary lower-bound case. An occurrence on the
**left** of a subtraction adds no reversal. If R occurs at several polarities, decide each occurrence;
do not globally replace the named permission or its shared answer with false. These arguments compose
for any number of individually eligible narrowed occurrences, with the other operands held fixed.

For the evidence rule, let E(r) be the linked evidence identities and H be the evidence satisfying
`U - R`. The row is admitted exactly when `target_read(r)` and there is no e in E(r) satisfying H.
Narrowing R enlarges H, enlarges the existential bad-link set, and shrinks the result. Several links
matter: one newly unreadable link hides the result even if other links remain readable. No links still
passes this condition. Keep each multi-valued traversal in its own ordinary relation subquery, including
filters, null handling, generic type tests, tuple caveats, expiry and the policy fence.

Retention is unchanged: profiles and reach answers use their current keeping rules; live targets stay
fresh-only; prepared maps remain pinned. Expiry does not itself invalidate remembered reach answers.
No cross-statement snapshot is promised. The proof is about the lowered data statement against its
ordinary result at execution; it does not make probes and execution observe one transaction snapshot.

### The PostgreSQL planner's bound is a separate claim

`Bound.LOWER`/`UPPER` are semantic approximations. `_BOUND` is a false Q containing `_PlannerBound`,
whose existing `as_sql` emits `(SELECT FALSE)`. It preserves a planning estimate without a granting row.
Do not conflate the two, and introduce no new SQL text in this work.

For a newly eligible no, `_const_relation` retains its current vendor and one-object conditions. For
profile-caused omission, `_left_out` retains its separate unprofiled compile: it emits a marker only
if the ordinary target was not compile-time false. `_bounded` still suppresses it at a Value or bound
parameter. `_field_relation`, `_attribute_relation` and `_stored_relation` propagate a bare marker to
the source type rather than build an empty target id set. `_one_bound`, `_or`, `_and` and `_union`
continue to keep at most one equivalent marker per relevant disjunction/id set.

`_negation` treats a bare positive `_BOUND` as `_not` does: its negation is `_TRUE`, with no correlated
`NOT EXISTS` around the marker. Such a one-row probe sizes no id set, as `_bounded` already recognizes
for a one-object reference. A marker nested inside an uncorrelated id set remains there.

**There is no proof that the same planning estimate survives arbitrary nested anti-joins.** `_not`
turns a bare `_BOUND` into `_TRUE`; `_and` can remove it beside `_FALSE`. In a wider union the marker
may stay in a local id set below two anti-joins. Its presence
in SQL does not prove the outer row estimate, join strategy or runtime is preserved. There need not be
one marker for the whole statement, and a marker removed by ordinary Boolean algebra is not a missing
authorization guard. Apart from the bare-marker rule above, preserve the existing algebra; do not attach a synthetic marker to the outer
permission to force a plan. Benchmark these shapes and refuse a performance claim if they regress.

### Question discovery and preparation

`CompileProgram.constant_questions` currently stops at every right operand and caches by root and
the decided inherited arms (pass 3.3).
Merely changing predicate guards cannot optimize questions found only inside the evidence's hidden
permission. Extend this owner with an explicit mode, default false, and include it in that memo key.

In the new mode, traverse `(key, polarity)` states, including odd states to reach even descendants.
Start positive, preserve polarity through references, relation subject sets, arrows, union and
intersection, and flip it only for a `-` right operand. Add a valid fixed-arrow question only in positive
polarity; keep following its targets at either polarity. Use `(key, polarity)` in the visited set: a key
reached first negatively must still be visited positively. The expression work list carries polarity
as well. Reuse the existing backing validation/dispatch rules, sorted deduplication and error ownership.
`schema.graph.Dependency.negative` records logical polarity, but unsigned `reachable()` or
`via_dependencies` alone cannot replace this expression-aware discovery.

Compose this with pass 3.3: use the decided constant arms only at a positive visit to a witnessed key;
an odd visit walks its full expression. Convergence may require full compilation of a witnessed key
inside a flat form even at LOWER. Discovery need not predict that flattening: a missed question leaves
today's ordinary arm, and no fact is used inside the barrier. Keep question collection conservative
elsewhere, with sorted deduplication shared across polarities.

Questions remain `(target_type, target_name, fixed_id)`, not occurrence paths or parity-tagged answers.
An answer found at an eligible even occurrence may be present at an odd occurrence, which must ignore it.
Discovery can overcollect questions inside UPPER flat convergence interiors. It can use questions in
LOWER flat forms. An actor whose only questions sit under even exclusions pays one additional
preparation statement when the mode is on, unless current matching answers already supply them.
Measure that batch separately from data SQL; do not predict flattening with a second discovery heuristic.

In `compile/read.py`, `_constant_witnesses` takes the discovery mode from the preparing row surface.
The existing own-first order is mandatory: a positive own witness prepares no reach answers. Otherwise
the existing pending reach batch owns the additional questions and existing signature sharing/retention.
`_constant_target_statement` and the two constant-statement builders keep the new mode **off**. Their
compilers can use the operation's preparation-time profile today; they have no supplied reach choices,
own fold or inherited choices. Do not describe them as universally profile-free. Data compilation can
have a different render-time profile and nested choices; equality relies on current facts and the
existing target-path and yes-selection guards, not byte-identical probe and data predicates.

### Statement keys and compiler memo

The existing owners already key the facts, independently of their occurrence's polarity:

- `_Operation.begin` includes the profile in `shape`; `_Operation.statement` prefixes every kept key
  with that shape. `_Scope.as_sql` obtains the render-time operation/profile.
- `_scope_statement` includes the own-fold bit, positive inherited-key tuple, model, root, candidate
  slots and all sorted known reach answers. A positive own witness returns its existing constant key.
- `_Scope` pins witness, inherited choices and the immutable answer map at preparation. Preparation
  questions do not become extra membership data fetched into Python.

These cover the same facts at even depth; no per-occurrence fact key is needed. They do **not** encode
the new eligibility mode. Pin that Boolean on `_Scope` at preparation, pass the same value to discovery
and rendering, and add an explicit mode discriminator to `_scope_statement`'s key when it is on, even
if the answer map is empty: a profile alone can change the statement. Off keeps its exact old key.
Do not put the mode in `_Operation.shape` or `unprofiled`: probes, TRUE proofs and other surfaces remain
unchanged. `_accessible_branches` must pin the same mode on its model-row `_Scope`. A supplied-context
branch remains on its current direct compiler path. `_Operation.compiler` only forwards an explicit
default-false parameter for the data compiler; it must not read the setting anew at each render.

`Compiler._holds` already memoizes key, identity, bound, relevant visits and `depth_possible`. Replace
its single context component by the pair `(self._negated > 0, self._converging > 0)`, or an exactly equivalent
eligibility encoding. The compiler's new mode is fixed for its lifetime. Bound distinguishes even/odd
ordinary polarity; the pair distinguishes legacy exclusion suppression from the new barriers. Keeping
only the old Boolean would let an eligible even-depth result escape into a convergence calculation.
Do not key by the unbounded counter value or by a new ancestor path that `_path` otherwise forgets.

The ordinary TRUE-union and constant-arm proof memos remain policy/shape memos: their fresh compilers
have the extension disabled and read no choices. Retention keys and the 512-entry statement-cache
budget do not change. Mode-specific statements and additional answer combinations can reduce reuse.

## Verification required of the build

Use `tests/test_even_exclusion_facts.py`, with policies and generators in
`tests/mechanism_policies.py`, both storage layouts. Keep small cases fast and mark heavy generated
cases `slow`, following `policies.seeds` and the reach module. The build brief owns the exact commands.

1. Correct-fact on/off equality over the existing generators and a generator with logical exclusion
   depths 1–4, aliases, recursive targets, unions and intersections between the levels. Include a multi-valued every-link
   rule with zero links, readable links and mixed readable/unreadable links.
2. Forced all-no, all-yes and random maps, empty/half/extra profiles, and stale positive and negative
   own/inherited witnesses: on is a subset of off with the same supplied facts at even and odd depth.
   Force every fixed-arrow question named by the policy, including questions discovery deliberately
   omits at odd depth. Pin a stale yes and a stale no on roles that occur only at odd depth.
   Include nonempty controls and cases where a stale fact really loses rows. Do not replace a subset
   assertion by equality merely because a particular fixture does not expose the narrowing.
3. Odd-depth flattenable recursion with an exclusion in its base at depth limits 1 and 2. Pin the
   executed profile, filtered-no and stale-yes-inside-intersection counterexamples, and the released
   inherited-witness defect. Removing the convergence barrier must fail them. Exercise stored tuple
   recursion and the two-hop field-path form. The own fold is suppressed by the same state.
4. A motivating-shaped fixture: result excludes unreadable evidence through a multi-valued link;
   `record_read` reaches a two-hop recursive field target (`_flat_self_path`) and a recursive role
   hierarchy whose probe is false under the profile. On data SQL must be strictly smaller than off
   and below a stated bound relative to the same granting `record_read`; assert id sets or SQL
   structure as well as bytes. Record the batch and data separately.
5. On every vendor, `_negation` maps a bare marker to TRUE. A compiled every-link scope, with
   PostgreSQL marker generation simulated on other vendors, must contain no correlated bare marker.
   Actual PostgreSQL `pg_delta` tests exercise it too. Nested markers inside uncorrelated id sets retain
   their existing algebra. SQL presence is not a substitute for planner measurements.
6. Discovery follows logical polarity, not `_negated` parity: depth-2/4-only questions, odd-only
   omissions, revisits at both polarities, recursion and decided-key pruning. Mode-on UPPER roots are
   rejected; no diagnostic barrier or invented diagnostic surface is added.
7. Parametrize the three existing key pins named in review F7, retaining their exact off keys. Pin the
   mode on `_Scope` through later settings changes, including empty maps and profile-only scopes.
   Check concrete row surfaces and embeddings, with unchanged point/correlated/tuple-only paths.
   Pin the reviewed denied recursive point check's statement count and text to legacy profile placement.
8. Validate the default-off setting like its neighbours. Existing selected suites must pass; identify
   any changed expectation caused by the convergence correction. Retain every 0026 yes guard.

## Benchmark

**Independent code-review evidence (review 09, SQLite).** These measurements were made by the
reviewer, not rerun by this build, and are separate from the build's PostgreSQL measurements below:

| Reviewer fixture | Off bytes / id sets | On bytes / id sets | Granting bytes / id sets | Preparation off → on |
|---|---:|---:|---:|---|
| Module every-link, profile on | 20,979 / 16 | 7,165 / 8 | 6,977 / 8 | 1 → 1 statement |
| Generic key, eight record types, profile on, no role held | 118,040 / 80 | 21,856 / 31 | 21,662 / 31 | 1 → 1 |
| Same generic key, profile off | 118,337 / 80 | 80,946 / 76 | 80,752 / 76 | 0 → 1; 9,081-byte question batch |
| Same generic key, staff or admin-via-include held, profile on | 118,040 / 80 | 41,972 / 39 | 41,778 / 39 | 1 → 2; 7,437-byte additional batch |

The generic-key fixture uses a multi-valued result-to-evidence link, eight GenericForeignKey targets,
a two-hop recursive field target and a recursive role hierarchy. Off and on returned equal rows.
The additional question statement costs 7–9 KB when profiles cannot rule out the roles or a role is
held. The reviewer did not measure PostgreSQL plans, planner memory or the composed application.

The reviewer also ran 1,160 generated policies: 13,760 forced-fact trials and 1,520 correct-fact
comparisons, with no subset or equality violation, plus 64 targeted attacks and 240 simulated-marker
comparisons. The random search used SQLite's denormalized layout and one member actor; it was weak
on convergence: partial or missing barriers failed only 1–4 of 400 convergence policies, and removing
witness gating or the memo's barrier state caused no generated failure. The named convergence and
memo regressions, plus inspection, carry those obligations. These are the reviewer's results, not
additional verification runs by the builder.

The focused build verification (PostgreSQL, server binding) measured the synthetic two-hop fixture
in `tests/test_even_exclusion_facts.py::test_motivating_read_shrinks_its_recursive_target`:

| Storage | Off: bytes / id sets | On: bytes / id sets | Same `record_read` granting: bytes / id sets |
|---|---:|---:|---:|
| Denormalized | 20,227 / 16 | 7,088 / 9 | 6,900 / 9 |
| Registry | 22,710 / 16 | 7,416 / 9 | 7,228 / 9 |

Off and on return `{1, 2, 3}` (zero links, one readable link, multiple readable links); the granting
control returns `{2, 3, 5}` because it requires a readable link rather than every link readable.
The test also passes on SQLite. It requires strictly fewer bytes and id sets, and on bytes no larger
than twice the granting control plus 2 KiB. These are data-statement measurements, not timing or
planner-memory claims. No existing SQL or kept-key expectation changed for the convergence correction;
the new inherited-witness regression pins the formerly admitted row. The benchmark below was added
but not run in this pass.

Add a standalone synthetic policy fixture `tests/bench/policies/every_link/` using the existing
`policy.zed`, `skeleton.json` and `profile.py` interface, with synthetic provenance. Do not edit or name
a consumer's export in this proposal. `tests/bench/standins.py` and `data.py` already load such a fixture;
`REBAC_BENCH_POLICY=every_link` selects it. Use profile sizing, FK locality and the existing cast/grant
configuration; do not introduce a separate benchmark runner or hand-written permission SQL.

The skeleton has result rows, evidence-link rows with a result FK, and fifteen record types. Evidence
links have nullable FK alternatives for their record targets; `record_read` is the union of the fifteen
target read arrows. Each target read has direct/group grants and fixed role arms, some behind an
intersection so that a held role is not always an own witness. Result read and evidence hidden use the
two permissions in the problem statement. Populate zero/one/many-link results, wide fan-out, all-readable
and mixed rows, and role-holder, ordinary-member, sparse and outsider actors. Include an independent
granting evidence read as the control and a recursive target whose parent is reached through a two-hop field path (`_flat_self_path`).
That target must carry most of `record_read`, including a recursive role hierarchy. A small optional
recursive arm would not detect the rejected whole-flat barrier.

In `tests/bench/run.py::MECHANISMS`, add an isolated profile-extension entry and an extension-plus-reach
entry, with the new flag explicitly false in the controls. Add it to the opt-in `all` combination and
include a control/extension pair in smoke. Do not attribute a row-scope or walk saving to this compiler
rule. `rebac.testing.compare_mechanisms` already accepts arbitrary settings combinations.

The benchmark is added but not run in this build pass. A later benchmark run should compare
`every_link` and the granting control as page, count, bounded-ID and broad reads, including one
statement embedding the permission twice. Use tiny SQLite for equality smoke; PostgreSQL 18, both
layouts/bindings, small and larger sizes for plans, with repeat count, JIT and preparation conditions
recorded. Capture rows, statement counts, preparation SQL versus data SQL, compile time, planning time,
execution time, planner memory, and the actual join/loop estimates under the anti-joins. The current
`reads`/`_explain` owners already collect statement SQL and plan totals; extend those owners for missing
breakdowns instead of treating wall time as compile time. Report medians and regressions as well as
gains. Compare with reach already on as in the supplied measurement, and separately with reach off.

The supplied 487.7 KB/298 MiB case is motivation only. A smaller R predicate is not a guarantee of a
smaller outer plan, and fewer data bytes may be outweighed by new questions or the yes rule's full-union
TRUE proof. Default-on adoption would require scale evidence beyond this build's test gate.

**Coordinator's benchmark run, PostgreSQL 18, policy `every_link`, size small, three repeats, with
`--explain`.** Rows equal under every mechanism in all six scenarios (no `DIFFERS`). `even` is the new
setting alone, `granting` is the same `record_read` in a granting position:

| Scenario, actor | SQL KB, today → even | Planner memory MiB | Planning ms | Execution ms | Wall ms |
|---|---|---|---|---|---|
| A page of 25 results, heavy | 194.4 → 136.2 | 66 → 50 | 107 → 85 | 103 → 101 | 200 → 149 |
| A page, light | 192.3 → 134.2 | 65 → 49 | 101 → 69 | 52 → 50 | 169 → 111 |
| All results (140), heavy | 194.4 → 136.2 | 66 → 50 | 107 → 67 | **59 → 245** | **145 → 226** |
| Count, heavy | 194.4 → 136.2 | 66 → 50 | 97 → 65 | **57 → 239** | **164 → 230** |
| All results, light | 192.3 → 134.2 | 65 → 49 | 103 → 62 | 30 → 55 | 146 → 109 |
| Embedded twice, heavy | 383.6 → 267.3 | 146 → 106 | 203 → 125 | 558 → 615 | 499 → 537 |
| Granting control, heavy (any mechanism) | 136.1 | 50 | 62 | 198 | 196 |

The data statement reaches exactly the size of the granting control. The role holder's statements are
unchanged (3.3 KB) except with reach also on, where one preparation statement of 6 KB is added. **Execution
is not uniformly better:** for the actor with many grants, the unpaged read and the count execute about
four times slower with the setting on, at the speed of the granting control, while planning is faster. The
fact-free form happened to execute faster there; the plans were not analysed. Paged reads and the light
actor are faster overall. This is one synthetic policy at one size: measure execution on the consumer's own
rows before enabling the setting, and do not make it a default without the scale evidence named above.

## Build ownership and approximate size

Before implementation, update `docs/ARCHITECTURE.md` and the setting catalog before code. Extend existing
owners; this proposal authorizes no new runtime module, registry, evaluator cache or public interface.

| Owner | Work | Approximate changed lines, not a budget |
|---|---|---|
| `src/rebac/compile/predicate.py` | Mode/convergence state, guarded uses, witness correction, marker and memo | 30–55 |
| `src/rebac/compile/program.py` | Polarity-aware discovery composed with decided arms and mode memo | 25–45 |
| `src/rebac/compile/read.py` | Explicit data-only mode, scope pin/key and discovery preparation | 25–45 |
| `src/rebac/conf.py` | Default and typed setting | 2–5 |
| `tests/test_even_exclusion_facts.py`, existing key pins and `tests/mechanism_policies.py` | Named regressions, forced-fact properties, generator, surface/key/settings coverage | 400–700 |
| `tests/bench/run.py`, benchmark documentation and the synthetic fixture | Mechanism entries, motivating fixture and separate batch/data reporting; no run | 300–700, mostly fixture data |
| Architecture, changelog and this proposal's status/evidence | Accepted behavior and measured limitations | 60–120 |

The review estimates roughly 80–150 production lines, replacing the original 160–330 estimate;
tests and benchmark fixtures dominate the build. These are estimates, not a budget.

## Known limits and remaining uncertainty

- The earlier design review's prototype lacked the witness correction and final marker rule; the later
  code review examined both and supplied the evidence above. Neither review measured the composed policy
  or PostgreSQL planner memory after this change.
- For LOWER-root row reads, the barrier retains full fact-free inputs in UPPER flattened convergence forms.
  LOWER flat forms and UPPER `_flat_self_fk` are monotone and receive eligible facts. Ordinary bounded
  unrolling remains eligible. No advisory fact may change a row read's convergence input, with either
  setting. UPPER point roots retain the legacy profile branch, which cannot authorize.
- The witness correction changes released behavior independently of the switch. Own/inherited keeping
  remains unchanged, including stale advisory choices and order-dependent narrowing outside convergence.
- Execution can be slower although the statement is smaller: in the benchmark above an unpaged read
  and a count ran four times slower for the actor with many grants (59 to 245 ms), at the speed of the
  same rule in a granting position. Not analysed.
- The exact relation between nested anti-join plans and the planner marker remains unmeasured. Removing
  a bare marker from a correlated negation follows the existing `_not` algebra; no claim about outer
  estimates, join choices or planner memory follows from its presence in another id set.
- The pre-existing `_flat_self_fk` nullable unique target-column defect remains. An ordinary recursive
  read can deny a row with a NULL target column while an own witness admits it. Keep the 0026 refusal to
  open recursive aliases; the larger ideal result is not the baseline, and this pass does not repair it.
- Every other 0026 yes guard remains: tagged/recursive aliases, filtered or caveated candidates, entered
  target paths, inherited-choice reach, shape-TRUE unions and unsupported source deadlines retain their
  unions. The whole-union TRUE proof still costs compilation.
- More even-depth questions can cost one extra preparation statement and more kept variants, including
  questions whose occurrences meet the convergence barrier. The 512-entry cache has no byte budget.
  Pruned questions are not remembered by that read. A later read needing one can pay its own probe.
- Facts can become stale across expiry, writes or rollback. Prepared maps stay pinned; long scopes can
  deny fallback grants until fresh preparation. No cross-statement database snapshot is promised.
- Caller negation of an entire ORM scope is outside this policy-polarity proof: complementing a narrowed
  scope widens it, as with existing profiles and witnesses. No new guarantee for `~Q(scope)` is made.

## Not in this proposal

No policy-language extension, universal-arrow operator, policy rewriting, new inference from model
ownership columns, new backend, authorizing cache, per-row Python membership data, new SQL marker,
isolation change, profile/witness retention change, recursive flattening repair, new inherited discovery,
point-check optimization or default-on rollout. The implementation must retain the ordinary result
where the stated eligibility and convergence barrier do not establish the contract.
