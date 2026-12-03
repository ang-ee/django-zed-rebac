# 0028: A check asks the row scope first

Status: **implemented, unreleased**, against 0.41.3, under coordinator ruling G6.
This replaces the reviewed point-compiler design; that design remains an alternative below.

## Problem

Single checks compile without the inherited witnesses and reach answers that shorten model-row
scopes. A top-level intersection such as `read & (file->read + message->read)` has no own constant
arm, even when `read` and the field targets contain administrator arms. The existing row scope can
decide the same row with much less SQL.

## Benchmark

The coordinator records the benchmark results.

## Contract

`REBAC_CHECK_ROW_SCOPE = False` is a new experimental mechanism under proposal 0020. When enabled,
an eligible concrete single check first decides its own constant-arm witness exactly as today.
A positive witness returns immediately, before new preparation. Otherwise the check asks the
existing model-row scope for this one candidate: the same identity decoding, `scope_expression` and CASE
verdict used by `compile/read.py::_held`, through a shared row-statement owner.

Only an executed candidate-row statement returning true may produce HAS. False, or no such row,
continues through today's `_point_result` and `_answer` unchanged. Those owners alone produce NO,
CONDITIONAL with its missing parameters, or `PermissionDepthExceeded`. A stale scope choice can
cost preparation and an attempt; it cannot be the reason a concrete check denies. No saved Boolean
is an authorization, and no fact is newly passed to a point compiler.

### Eligibility and order

All conditions are required:

- Enforcement is on (the backend's existing early return owns this).
- The new switch is on and `current_evaluator()` is present.
- `context is None`; a supplied context, including `{}`, is excluded.
- No explicit consistency (`fresh=False`) and no `uncommitted_relationship_writes(using)`.
- The request is `check`'s validated, concrete, nonempty-id branch.
- `model_for_resource_type` returns a model for which `stores_rows` is true, and the id is canonical
  under `resource_id_attr` and `identity_codec`, as `_held` requires.

`check` applies eligibility before calling `_row_scope_yes`, beside `_point_result`. That helper
begins an operation for its existing own witness with `recheck=True`. If non-positive, it calls
`scope_expression` directly, the sole preparation owner. Its `_Scope` carries the inherited choices,
known reach answers and even-exclusion mode. Advice means a nonempty inherited set, or a known
reach answer whose question is not one of the root's own constant arms. `Compiler.constant_arms`
enumerates those arms; their fixed arrows map directly to `(target type, permission, fixed id)`.
No second discovery walk is needed. **Without advice there is no attempt.** A profile, an own-negative
fold or even mode alone never triggers one. Reach need not be enabled when an inherited choice exists.

The shared row-statement owner uses `_base_manager`, canonical native identities and the existing
CASE expression, one statement per 500 candidates. It yields native identities; `_held` maps them
back to wire ids exactly as before, retaining its SQL and behavior. The single check supplies one
candidate and accepts only a returned native identity equal to that candidate. A different identity
(for example, a case-insensitive text match) is a miss. Integer candidates retain `_known_identities`' slot-bound
scope; text and UUID identities retain the general scope behind the candidate filter.
An unsupported identity raises `rebac.E014` on an eligible check, as `held` does.
With `REBAC_TRUSTED_IDS`, the row scope's trust in stored ids now also reaches checks.

After any miss, invoke the existing point path, including its own witness, profile refresh/retry,
generic content-type preparation and uncertainty classification. An own negative already submitted
is served without another probe under the existing witness rules; no `skip_own` variant is needed.
Return either helper yes with `operation.policy` through `_answer`, preserving the result and reason.

Off leaves the old statements, keys and counts unchanged. Bulk (`check_many`, `_check_chunk`,
`_points`, `check_bulk_permissions`), `_held`'s fallback, empty-id checks, `grants_all`, subject lookup,
preflight's virtual candidate and calls outside an evaluator retain their paths. Real target checks
delegated by preflight may qualify. Noncanonical ids and types without stored models stay ordinary.
An otherwise eligible canonical id with no row is different: absence is learned by the attempt,
which then falls back. It cannot have byte-identical SQL to off without an additional existence
oracle; the build brief's absent-row opt-out wording conflicts with its explicit missing-row fallback.

### Why a yes is sound

The relied-on contract is: **the row scope's LOWER at an existing row implies the point LOWER at
that row's canonical wire id**. Profiles and witnesses (0018/0019), reach choices (0026) and their
eligible uses under exclusions (0027) only narrow that row scope. Selected arms, field edges,
identity conversions and policy fences are checked by the executing statement.

This is a tested cross-surface contract, not implication by construction between two point
predicates. `tests/reference_harness.py::assert_scope_matches` already compares these surfaces;
`held`, `held_many` and queryset writes already authorize from the row scope. The known nullable
`Compiler._flat_self_fk` discrepancy is in the safe direction: the scope can be narrower than the
point. It is not repaired here, and a miss recovers through the point. New differential tests exercise
arbitrary fixed-target answers and eligible inherited choices on this same implication. A discovered
widening blocks this mechanism for the affected case; recovery cannot repair a false positive.

The scope uses live generic-field filters rather than `PointRow` pruning. That can enlarge SQL for
many generic target types. No generic arm or content-type guard is removed by this pass.

### Freshness, caching and cost

Explicit consistency and uncommitted relationship writes are ineligible: no additional operation,
scope preparation or attempt runs. Their statements are exactly those of the setting off. The
explicit-consistency regression requires that equality and a HAS result after a grant.

There are no new statement keys or caches. The existing scope template includes its profile,
inherited set, answer map, even mode and candidate slots. Final decisions use only the evaluator's
existing backend/schema/relationship-generation and alias rules; an attempted false is never stored
as a decision. A final-decision cache hit returns before this work. Direct backend calls inside an
evaluator reuse preparation but do not automatically use that final-decision cache.

Let P be profile acquisition, W the own witness, I the pending inherited-witness batch, Q the pending
reach batch, S the candidate CASE statement, and O the entire ordinary point path. Policy/caveat
preparation and generic type reads are counted separately where applicable.

| Case | Cost |
|---|---|
| Positive own witness | Exactly today's P/W and verdict work; no scope preparation or S |
| First eligible yes | P/W, scope preparation I/Q and S; no point LOWER |
| Repeated yes in one scope | S, plus any preparation not reusable; an own positive still follows today's recheck rule |
| First eligible miss | Preparation and S, then O, including its denial profile refresh and any UPPER/depth/residual work |
| Repeated miss | S and O; reusable I/Q disappear, ordinary denial refresh does not |
| No advice, including only root-own reach answers | No S; ordinary path. Scope preparation can still cost Python work and inconclusive inherited probes |
| Transaction without uncommitted relationship writes | Profile/reach can be reused; final decisions/own positives are unkeepable unless covered by `read_snapshot` |
| Explicit consistency | Exactly O, including its freshness rules; no new operation or scope preparation |
| Uncommitted relationship writes | Exactly O; no new operation or scope preparation |
| Live-backed target | Its reach question is fresh-only; the executed scope rereads live fields |
| Outside an evaluator / final-decision hit | Respectively today's path / no backend preparation |

A denied check costs the additional preparation and one candidate statement; a missed scope does
not replace any required ordinary decision. With no caveats/generic columns/own or inherited probe,
a reusable profile, one pending reach batch and ordinary nonconstant predicates, a first yes adds
Q+S in place of point LOWER; repeated yes needs S. First/repeated no add Q+S / S before ordinary
LOWER and its profile refresh. The tests pin concrete counts, including volatile transactions.
Extra work on denied checks is an expected tradeoff, not a speedup claim.

## Setting and unchanged surfaces

Declare `REBAC_CHECK_ROW_SCOPE` in `conf.py::_DEFAULTS` and `_TYPES`, with `_bool(closed=False)`.
Invalid values read as off and report `rebac.E028`; the declared name is known to `rebac.W017`.
No new check ID, public argument, migration or `CheckResult` state. It is independent of the reach
switch. `rebac explain` remains unchanged. Existing deployments with reach enabled do not acquire
extra point statements until they enable this separate switch.

The runtime changes are confined to `compile/read.py::check`, the shared `_held` row-statement
owner, and `conf.py`. No changes to `predicate.py`, `program.py`, `evaluator.py`, the point owners or
the bulk owners. Tests, benchmark cells and documentation are the other build work.

## Existing gaps, separate corrections

- **Empty-id stale reach denial.** With `document#update = folder->edit` and
  `folder#edit = (admin->member + editor)`, a list pins admin reach no. An out-of-band grant makes the
  actor admin. An unsaved document's empty-id check misses its row-dependent point probe, then can
  answer NO through `accessible_ids().exists()` using stale reach, even after its profile refresh.
  Reach off can answer HAS. Repair requires fresh comparison or ordinary enumeration for that
  caller, separately; this mechanism excludes it.
- **Bulk stale profile denial.** `_check_chunk` has no single-check profile comparison/retry. A
  cached profile can hide an out-of-band grant. Bulk remains entirely unchanged, not repaired by
  adding a scope attempt.
- **Kept final decisions after out-of-band writes.** An evaluator hit can return without backend
  work. Writes bypassing generation invalidation can leave that decision stale. Preserve this
  separate cache contract; backend recovery tests must execute the backend.

Several READ COMMITTED statements do not constitute one snapshot. Existing expiry, policy-fence,
caveat-preparation and recursion limits remain. Subject lookup, `grants_all`, tuple-only enumeration
and correlated subject projections gain no mechanism here.

## Alternative considered: facts in the point compiler

The first draft fed inherited choices, reach answers and even mode into an optional LOWER point
compile, then ran ordinary LOWER on a miss. Review 10's verdict was **sound with changes**, based on
source inspection, not executed tests. Its implication argument is stronger: the attempt narrows
the ordinary point predicate by construction, and keeps `PointRow` pruning. It remains an option
if measurement shows the row scope loses on a policy.

Required changes before reviving it are F1–F4: (F1) only known answers/inherited choices count as
advice, and identical attempted/ordinary compiled SQL and parameters execute once; (F2) record the
empty-id stale-reach gap above; (F3) test a negative generic position whose CT changes after pruning,
fresh-batch grant races, and compile-time-false recovery; (F4) remove `skip_own`, since existing
witness caching already serves a submitted own negative without another query. Bulk stays deferred.

G6 chose the row scope because the supplied measurement captured the win, facts keep one lowering
owner, and the implementation and test surface are much smaller. Python compile time, generic and
non-integer identities, denied calls, transactions and repeat calls remain benchmark dimensions.
The build adds labeled held/denied administrator/member point cells to the existing policy profiles,
returning complete results and separating preparation, scope, LOWER, UPPER and depth phases. This
pass does not run those benchmarks.

## Build evidence

The first/repeated counts in `test_first_and_repeated_counts`, with profiles enabled and one pending
reach question, are identical in both layouts:

| State | Held off: first / repeat | Held on | Denied off: first / repeat | Denied on |
|---|---:|---:|---:|---:|
| Ordinary evaluator scope | 2 / 1 | 3 / 1 | 3 / 2 | 5 / 3 |
| Transaction without a relationship write | 2 / 1 | 3 / 1 | 3 / 2 | 5 / 3 |
| Explicit consistency | 2 / 2 | 2 / 2 | 2 / 2 | 2 / 2 |
| Uncommitted relationship write | 2 / 2 | 2 / 2 | 3 / 3 | 3 / 3 |

`test_actual_attempt_is_smaller_than_point` recorded these SQL bytes. The member fixture uses
recursive role membership; a small direct-role union does not establish a savings guarantee.

| Actor and permission | Denormalized: ordinary LOWER → attempt | Registry: ordinary LOWER → attempt |
|---|---:|---:|
| Administrator, top intersection | 9,418 → 1,667 | 10,402 → 1,995 |
| Member, union of arrows | 11,058 → 9,489 | 12,535 → 10,145 |

The review regressions cover a remembered own positive after an out-of-band revocation, an absent
ungranted candidate, an own-negative fold alone and an own-only reach answer. The caveat and recursion
policies from `test_compile_semantics.py` have fast switch-matrix equality and forced-fact implication
cases, including a forced negative own witness. The longer generated run remains `slow`.
PostgreSQL, slow generated cases and tier 3 remain coordinator checks.
