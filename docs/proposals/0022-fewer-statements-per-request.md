# 0022: Fewer statements per request

Status: **proposed, not accepted.** Recorded by the owner's choice on 2026-12-01, with a fourth candidate of the
same diagnosis shipped in 0.39.2 and 0.39.3 (the program `lookup_subjects` walks is kept with the policy). Nothing
here is built.

## Problem

An application's console query that lists the identities a user may act as was diagnosed for its statement count.
Besides the program rebuilt at each lookup (fixed in 0.39.3), three library paths send one or more statements per
item where the question is about a set of items, or repeat a read the request has already made.

## Candidates

### 1. A batched create check

`check_new(subject, action, resource_type, ...)` answers whether an actor may create a row of one type, with its
own statements. A screen that asks it for many types at once (which create actions to offer) pays for each. The
equivalent question about stored rows is batched already: `check_many` sends one statement per chunk of items.

- **Shape:** `check_new_many(items)` beside `check_many`, items of `(subject, action, resource_type, proposed
  relationships)`, answered by the same compiled create statements grouped into chunks.
- **Contract to keep:** every answer equals `check_new` for the same item; a failing item does not decide another.
- **Size:** moderate; new public API.

### 2. The grant profile read once per scope on a denial

Before a point check answers no inside an evaluator scope, it reads the actor's grant profile again
(`_point_result`, `compile/read.py`), and decides anew if the profile moved: a check is exact. A view that checks
many rows the actor cannot read pays one profile statement per denial.

- **Shape:** read the profile again at most once per scope for a denial, or once per scope and actor.
- **Trade-off, to be decided first:** a relationship written by another process during the request is then not
  seen by a later denial in the same scope, so a check could answer no where reading the profile again would have
  answered yes. Today a no is never decided on a profile older than the check. Writes made by the library in the
  same process already mark the profile stale (`mark_relationships_changed`) and would keep doing so.
- **Size:** small; changes what a denial guarantees.

### 3. Batched candidate checks in `lookup_subjects`

`lookup_subjects` names its candidates by walking the policy from the resource, then decides each with its own
point check (`_point_result`, several statements per candidate).

- **Shape:** decide the candidates together, as `check_many` does for items: one statement per chunk at the lower
  bound, the content types of the resource read once as now.
- **Contract to keep:** the subjects returned are those the per-candidate checks return, in the same order.
- **Size:** moderate; no API change.

## Related

The per-process statement cache keeps 512 compiled statements (`_LIMIT`, `compile/read.py`). A read of one model
by one grant profile can use 10 to 15 of them, so a process serving many users with distinct profiles may evict
and rebuild statements during normal traffic. Since 0.39.2 a rebuild costs tens of milliseconds; whether the limit
should be larger, or a setting, needs a measurement on such a deployment first.

## Before any of these is built

Measure each on the request that motivated it, statements and time, and run the read-path gates (the scale matrix
in both storage layouts, the policy benchmark). Candidate 2 needs the owner's decision on the trade-off.
