# `django-zed-rebac` — Architecture

> Status: **alpha implementation guide** — specifies 0.25.0 (permissions compiled to queries).
> Last updated: 2026-10-02
> Audience: Django integrators evaluating fit, contributors, framework authors building on top.
>
> Companion docs:
> - [ZED.md](./ZED.md) — schema authoring guide. How to write `permissions.zed` for users, groups, agents, Celery tasks, MCP tools, and arbitrary entities.

---

## TL;DR

`django-zed-rebac` is a **drop-in REBAC engine** for Django 6.1 projects. Add it to `INSTALLED_APPS`, declare your authorisation schema in a per-package `permissions.zed` file, and every queryset, save, and method call is gated against the effective user — without rewriting your viewsets.

Core capabilities:

- **The SpiceDB schema language**, hand-authored as `.zed` files shipped per package. Loaded into DB tables on install/upgrade with `noupdate=True` semantics that preserve admin edits.
- **One local backend:** `LocalBackend` compiles permissions to queries over the application's own tables and the relationship table, so the library stores no row per application row and a write is visible to the next read. Zero infrastructure; no build step. `REBAC_BACKEND` accepts only `"local"`; a remote adapter is roadmap work.
- **A `RebacMixin` model mixin** that, by inclusion, replaces `Manager.objects` with a permission-aware variant. Every read scopes to the effective user; every write checks before SQL is issued.
- **Three storage tiers, three editors:**
  - **Tier 1 — Structural.** Per-package `permissions.zed`, code-shipped, DB-loaded.
  - **Tier 2 — Override.** Admin-editable tweaks on top of the package baseline.
  - **Tier 3 — Relationship.** The actual edges in `Relationship` rows.
- **One unified check API:** `check_access(op)` / `has_access(op)` / `accessible(op)` (borrowed from Odoo 18's PR #179148 unification). No model-level vs record-level split at the call site.
- **`Model.objects.with_actor(actor)` / `instance.sudo(reason=...)`** — distinct verbs for distinct intents. The actor is any `SubjectRef` — a Django `User`, a registered `Agent`, an `agents/grant` (agent-acting-on-behalf-of-user), an `auth/apikey`, or any `@rebac_subject`-registered object. `as_user(u)` and `as_agent(agent, on_behalf_of=u)` are typed shorthands. Mandatory `reason` on bypass, originating uid preserved through bypass for audit (Odoo `env.su` / `env.user` independence).

The plugin maps Django User/Group objects onto configured subject types, defaulting to `auth/user` and `auth/group`. Applications declare every subject definition their relations reference; automatic base-schema emission is not implemented. Agent, grant, API-key and service-account definitions likewise belong to consumer apps.
- **Strict-by-default**: a queryset that escapes its actor scope raises `MissingActorError` rather than silently returning all rows.
- **Consumer-defined agent delegation:** applications can express delegation and capability conditions through grant objects, relations and permission intersections. The engine evaluates the declared graph; resolving a grant subject neither creates its relationships nor inherits the user's permissions.

What `django-zed-rebac` deliberately does **not** ship: a `User` model, auth providers, login UI, session handling, GraphQL admin endpoints. Those are orthogonal — use `django.contrib.auth` (default) or any of `django-allauth` / `dj-rest-auth` / your own. Downstream frameworks may layer on top to provide polymorphic Subject types (`auth/apikey`, `agents/agent`, `agents/grant`, …), GraphQL admin surfaces, and Grant-pattern wiring; nothing here is coupled to any specific framework.

For schema authoring, see [ZED.md](./ZED.md).

---

## Quickstart

Install, declare the schema, attach the mixin, then migrate and sync.

### 1. Install and add to `INSTALLED_APPS`

```bash
pip install django-zed-rebac
```

```python
# settings.py
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    # ...
    "rebac",
]

AUTHENTICATION_BACKENDS = [
    "rebac.backends.RebacBackend",
    "django.contrib.auth.backends.ModelBackend",
]

REBAC_BACKEND = "local"
```

### 2. Ship a `permissions.zed` next to your app

```zed
// blog/permissions.zed
// @rebac_package: blog
// @rebac_package_version: 0.1.0
// @rebac_schema_revision: 1

definition auth/user {}
definition auth/group {
    relation member: auth/user
}

definition blog/post {
    relation owner:  auth/user
    relation viewer: auth/user | auth/group#member | auth/user:*

    permission read   = owner + viewer
    permission write  = owner
    permission delete = owner
}
```

Add to your `AppConfig`:

```python
# blog/apps.py
class BlogConfig(AppConfig):
    name           = "blog"
    rebac_schema     = "permissions.zed"   # relative to the app's package dir
```

### 3. Mix into your model

```python
# blog/models.py
from django.db import models
from rebac import RebacMixin

class Post(RebacMixin, models.Model):
    title  = models.CharField(max_length=200)
    body   = models.TextField()
    author = models.ForeignKey("auth.User", on_delete=models.CASCADE)

    class Meta:
        rebac_resource_type = "blog/post"
```

### 4. Sync and use

```bash
python manage.py migrate              # creates the library's tables
python manage.py rebac sync           # loads permissions.zed into the schema tables
```

```python
# blog/views.py
def post_detail(request, pk):
    post = get_object_or_404(
        Post.objects.with_actor(request.user),    # generic verb
        pk=pk,
    )
    return render(request, "post.html", {"post": post})

# Equivalent shorthands for the Django-User / agent cases:
# Post.objects.as_user(request.user)
# Post.objects.as_agent(agent, on_behalf_of=request.user)
```

The same flow works in DRF, Celery tasks, GraphQL resolvers, management commands, and MCP tools. See [§ Surface integrations](#surface-integrations).

---

## Conceptual model

`django-zed-rebac` is a faithful Django port of [Google's Zanzibar paper](https://research.google/pubs/zanzibar-googles-consistent-global-authorization-system/) as implemented by [SpiceDB](https://github.com/authzed/spicedb). Five core concepts:

| Concept | What it is | Example |
|---|---|---|
| **Subject** | Who is acting. A typed reference: `subject_type:subject_id`. | `auth/user:42`, `agents/agent:claude_v3` |
| **Resource** | What is being acted upon. A typed reference. | `blog/post:99` |
| **Relation** | A typed link from a subject to a resource. Usually rows in the `Relationship` table; field-backed relations are sourced from a Django FK and const-backed relations resolve to one fixed object id. | `blog/post:99 #owner @ auth/user:42` |
| **Permission** | A computed expression over relations. Defined by the schema, never written by applications; `LocalBackend` compiles it to a query when it is read (see [Compiled permissions](#compiled-permissions--the-localbackend-read-path)). | `permission read = owner + viewer` |
| **Caveat** | A CEL expression evaluated at check time against runtime context. | `permission read = viewer with ip_in_cidr` |

Two built-in actor terms, `anonymous` and `authenticated`, may appear
directly in permission expressions. They are schema-level grants, not
relationship rows and not user-declared definitions. `anonymous`
matches the canonical anonymous SubjectRef typed by `REBAC_ANONYMOUS_TYPE`
(default `auth/anonymous:*`); `authenticated` matches any non-anonymous
resolved subject. New relations under either name are refused by schema admission
and ORM writes. Legacy stored namesakes still load, with E029 reporting them;
inside an expression the names retain their built-in meaning. A stored member
is read only by a check of its name or an arrow to it. See "Anonymous
subject — built-in" below for the typing rationale.

The fundamental check operation: `check_access(subject, action, resource, context)` returns one of:

- `HAS_PERMISSION` — granted.
- `NO_PERMISSION` — denied.
- `CONDITIONAL_PERMISSION(missing=[...])` — the schema's caveats need context that wasn't supplied. The caller may retry with additional context.

This three-state result mirrors SpiceDB exactly and is critical for layered checks (e.g., a fast first-pass without context to confirm a relationship exists, then a second pass with context to evaluate caveats).

Relationship-pinned caveat context takes precedence over request context, as in
[SpiceDB](https://authzed.com/docs/spicedb/concepts/caveats). Request parameters
may fill missing values but cannot replace stored policy constraints. A stored
relationship must match both the subject shape and the caveat name of one
declared allowed-subject alternative. Required caveats cannot be omitted;
undeclared caveats and expirations are rejected on writes and stale invalid
rows do not authorize reads. Expired relationships are absent on every graph
hop. Enumeration APIs return only unconditional grants: a conditional exclusion
must not become an allow when its missing context is omitted.

### Three storage tiers

```
┌─ Tier 1: STRUCTURAL ───────────────────────────────────────────┐
│  Source: <app>/permissions.zed (code, in PR)                    │
│  Store:  SchemaDefinition / SchemaRelation /                    │
│          SchemaPermission / SchemaCaveat                        │
│  Loader: manage.py rebac sync                               │
│  Editor: engineers via PR (admins via Tier 2)                   │
├─ Tier 2: OVERRIDE ─────────────────────────────────────────────┤
│  Source: admin actions (your app's admin UI)                    │
│  Store:  SchemaOverride                                         │
│  Loader: applied lazily on top of Tier 1                      │
│  Editor: admins                                                 │
├─ Tier 3: RELATIONSHIPS ────────────────────────────────────────┤
│  Source: signals, sharing UIs, sharing APIs, Django FK fields    │
│  Store:  Relationship, plus field-backed structural relations    │
│  Loader: written transactionally                                │
│  Editor: application code + admins                              │
└────────────────────────────────────────────────────────────────┘
```

No tier is copied. `LocalBackend` reads Tier 3 and the backed application
columns when a permission statement runs, under the policy of Tiers 1 and 2.

**Critical invariant:** Tier 1 is the only place new relation types and permission expressions can introduce graph shape. Tier 2 may tighten / loosen / disable / additively extend, but a relation referenced by an override must already exist in some package's `permissions.zed`. This protects against the "admin invents `auditor` relation, no code writes `auditor` rows, every read returns nothing in production" failure mode.

### Field-backed structural relations

A relation may be annotated with `// rebac:field=<field_name>` when the
relationship is already represented by a forward Django FK or one-to-one field:

```zed
definition blog/post {
    relation folder: blog/folder // rebac:field=folder
    permission read = folder->read
}
```

This is library-owned projection metadata, not a new SpiceDB semantic. The
parser stores it on `Relation.backing`; `rebac sync` persists it on
`SchemaRelation.backing`; `rebac build-zed` omits it from the generated SpiceDB
schema.

`LocalBackend` reads the relation's edges from the Django column, through the
model's `_base_manager`, in the statement that evaluates the permission, so
application default managers cannot move the authorization boundary (a base
manager the model declares itself must return every row; see
[What gets installed](#what-gets-installed)). The column is the only copy of
the fact: a write to it is visible to the next read, and it is gated as
described under [Writes](#writes). Tuple
writes/deletes targeting the backed relation raise `SchemaError` with the
actionable Django field to update instead.

The same field backing supports forward, reverse, and many-to-many lookup
paths with source-model filters. Target predicates and filters are composed
in one Django `.filter()` so they constrain the same through row. Attribute
backing exposes virtual containers derived from a scalar subject column;
fixed `resource`/`value` bindings own just that container, leaving other IDs
tuple-backed. The native AST codec owns parsing and schema persistence.

The schema validator rejects backed relations with subject sets, wildcards,
specific ids, caveats, or expiration. Multiple subject types require a field
backing with `"generic": true`; other backings keep one subject type. `rebac.E009`
validates every Django path, lookup, and target model. The compiler and the
write gates share these resolved backings.

A write never widens what anyone can do (invariant 5d). Changing a column,
path row or through row that a backing reads requires `write` on every
affected row of the relation's declaring type, for the edge as stored and the
edge as written; a resource row whose watched column changes is a resource
whose edges change, and needs its own `write` too. A declaring type that has
permissions but none named `write` (one that names it `edit` or `update`)
refuses such a write: `MissingActorError` without an actor, `PermissionDenied`
naming the missing permission with one, and only `sudo()` writes it. A
definition with no permissions at all, such as `auth/user`, puts no gate on
its backing columns. Each write path that applies the rule is listed under
[Writes](#writes).

The gate finds the old and the proposed source rows through the unchanged
prefix of each affected path, unions their ids per declaring type and checks
them with the compiled permission predicate on the write alias, in one batch
per type. A through-table gate takes the changed `(source, target)` pairs in
the through table's own field order, so the owner is the row the source
column names, the declaring parent of a multi-table child included, and only
declaring rows at the path prefix before the M2M hop are queried. Using the
full path would compare target PKs to source PKs and miss edges when the two
sequences differ. Attribute-backed changes check the old and the proposed
container ids. A denial happens before the write and is audited after the
owning transaction unwinds.

Dynamic attribute containers are named by the canonical Python spelling of the
column value (`ResolvedAttributeBacking.container_id_of`); a non-canonical id
such as `"01"` for integer `1` names no container. A statement compares
attribute columns in SQL, which follows the column's database collation, while
the write gates and the Python evaluators compare strings exactly. Give attribute
columns a deterministic, case-sensitive collation (MySQL's default `*_ci`
collations are not) so the two agree. Dynamic attribute fields need a canonical
integer, text or UUID codec (`rebac.E014`). Boolean, Date and Decimal dynamic
containers are refused; a fixed `resource`/`value` anchor does not
encode its attribute value as an identity and remains supported. `rebac.W009`
warns, best-effort, about case-insensitive attribute collations.

#### Relations backed by a GenericForeignKey

A polymorphic edge model (an attachment, a tag assignment, a binding of a
page to any record) names its target through a `GenericForeignKey`. A field
backing may name a `GenericForeignKey` of the declaring model. A single-type
relation holds the edge rows whose content type is that type's model. Since
0.50, `"generic": true` permits several types in one relation:

```zed
definition tags/tag_assignment {
    relation tag:   tags/tag      // rebac:field=tag
    relation parent: parties/party | storage/file // rebac:field={"path":"target","generic":true}

    permission create = parent->write
    permission delete = parent->write
    permission read   = (tag->read & parent->read)
}
```

- **The canonical model.** A row is named by its canonical model: a proxy by
  its concrete model, and a multi-table child, along the chain of parent links
  that are its primary key, by its topmost ancestor with a resource type. A
  child and its typed parent share one set of edges.
  `rebac.generic_target(row)` returns the content type, the object id and the
  `ObjectRef` an edge stores and names, and `GenericTarget.lookups(model,
  name)` the filter keywords for an edge model's `GenericForeignKey`. A row
  with no typed model in its chain raises `ValueError`.
- **What the declaration needs** (`rebac.E009` otherwise): the marked field
  is a `GenericForeignKey` on the declaring model, never a multi-hop path.
  Each subject type has no subject relation or wildcard; its model is its own
  canonical model (otherwise edges, stored under its ancestor, would never match); the
  type's identity is its primary key (the object id stores a primary key and
  nothing joins it to another column); the object id field holds values of
  the primary key's type (integer columns of any width match each other); and
  filters, if any, name the edge model's own local columns. One filter set
  applies to every arm. Two declared types resolving to the same canonical
  model are refused. Without the marker, parsing and `rebac sync` refuse
  multiple subject types, including on plain FK backings.
- **Arrows.** `parent->p` is the union of the same arrow over separate
  per-type relations with identical paths and filters. Untagged arrows compile
  to byte-identical SQL and parameters for scope, point, constant, accessible
  and bounded `held`/`held_many` statements when the per-type arms follow the
  multi relation's declaration order. `lookup_subjects` has equal answers and
  the same statement multiset, but its residual traversal may reorder queries.
  Override-tagged arrows and bare relation references take a nested union path;
  their answers agree, but byte identity is not promised. As in SpiceDB, a type
  with no relation or permission named `p` contributes nothing. `rebac.W024`
  warns when the target is missing on some or all subject types, for every
  relation kind, across composed installed sources and stored policy. It emits
  one warning per relation/target, listing the affected permissions; it does not
  refuse the policy. Silence one target with
  `SILENCED_SYSTEM_CHECKS = ["rebac.W024:tags/tag_assignment#parent->p"]`.
  The relation-only key `"rebac.W024:tags/tag_assignment#parent"` remains a wider
  silence for every target through that relation; `"rebac.W024"` silences the check. An unknown content type also
  contributes nothing. Keep per-type relations when targets, filters or
  selected subsets differ.
- **Reads.** At an edge row the relation over `T` is the content type of `T`'s
  model and an object id among the primary keys of `T`'s rows that hold the
  target permission. Nothing constrains the object id, so the predicate reads
  the target's rows, and an edge whose target row is gone names
  nothing and grants nothing. The content type is compared with the one id
  its natural key selects, a scalar subquery evaluated once, which lets
  PostgreSQL probe the type column's index with that value; an `IN`
  semi-join can instead be planned to read every edge row before matching
  the type. The comparison sits only in positive filters (an exclusion wraps
  it in `NOT EXISTS`), where a missing content type grants nothing, as an
  empty set would. A scope over the edge model is the compiled
  predicate as for any resource, so the edges of one record are
  `Edge.objects.with_actor(actor).filter(**rebac.generic_target(record).lookups(Edge, "target"))`.
- **Writes.** Creating an edge needs `create` on the edge as proposed: the
  candidate's content type and object id become a proposed relationship of
  the relation whose type they name, and an edge to a type no relation names,
  to a model with no resource type, to a non-canonical content type or to a
  row that is gone has no arm. Deleting needs `delete`. Under an actor (and
  no sudo), a write that changes the content type or object id is refused:
  the gates check the edge as stored, so an edge is deleted and created,
  never moved. An instance save compares the two columns with the row its
  primary key names, as stored; a queryset update, scoped or through the
  base manager (a `GenericRelation` manager's `add()` and `set()` re-point
  edges that way), is refused when it names either column. The refusal
  covers proxies and multi-table children of the edge model. Tuple writes to
  these relations raise `SchemaError`. An edge whose target row is gone has
  no arm in `delete`: it is removed under sudo, or with its target by a
  `GenericRelation` cascade.
- **A primary key reused** by a new row of the target model picks up the
  edges that named the deleted row, as tuples do when an identity is reused.
  Delete edges with their target (a `GenericRelation` on the target model
  cascades them) when primary keys can be reused.

**Upgrading to the multi-type form.** `permission_sources()` reports the one
relation and its arrow, instead of the retired per-type names. Stored overrides
naming those retired relations stop narrowing: `rebac.W010` warns and
`rebac sync --check` lists every active override newly stranded by the real sync
and rolls all changes back. Apply refuses new `tighten`, `disable` or `recaveat`
strandings unless `--allow-stale-overrides` explicitly acknowledges that loss.
Review and replace them before retiring the names. 0.42.x and earlier refuse any
stored `"generic"` key, even on a single-type relation, and fail the entire
schema load and every read; upgrade every reader before publishing a marker. This is a
schema change, with no runtime backing-to-tuples exporter.

#### Backings are `LocalBackend`-only until the projector ships

Every backing kind below is read from its columns by `LocalBackend` and omitted from
the exported `.zed`. A future remote adapter will need the roadmap's
library-owned projector to materialize these relations as ordinary tuples.
The projection burden differs per kind:

| Backing | Edges the projector must maintain |
|---|---|
| Forward FK / one-to-one (`rebac:field=folder`) | one per source row holding the FK |
| Reverse, many-to-many and filtered paths (`rebac:field={"path":...}`) | one per distinct `(source, target)` pair whose through rows satisfy the filters |
| Dynamic attribute container (`rebac:attribute={"field":...}`) | one per qualifying subject row, into the container named by its column value |
| Fixed attribute container (`rebac:attribute={...,"resource":...,"value":...}`) | one per subject row whose column matches the declared value |
| Const (`rebac:const=<id>`) | one per source row, all pointing at the fixed target |
| Lineage (`rebac:lineage={...}`) | one per `(row, ancestor)` pair; a move rewrites O(subtree × depth) tuples |

#### Lineage-backed relations

A lineage relation reads a row and its ancestors from an application-maintained
materialized path. It names its own type, with no subject set, wildcard, id,
caveat or expiration. An arrow reaches a non-recursive permission; an arrow
to a recursive permission is refused by `rebac.E009`.

```zed
definition storage/folder {
    relation owner: auth/user // rebac:field=owner
    relation lineage: storage/folder // rebac:lineage={"parent":"parent","path":"path","scope":["drive"],"width":12}
    permission base = owner
    permission read = lineage->base
    permission write = lineage->base
}
```

**Declaration.** `path` names a bounded `CharField`, `parent` a self foreign key
(or one-to-one), `scope` an optional list of columns, and `width` a mandatory
positive integer. Optional `segment` names an integer column; it defaults to
the model's identity attribute. `LineageBinding(path, parent, width, scope=(),
segment=None)` is stored on `Relation.backing`. The JSON codec adds
`"kind":"lineage"`, omits empty scope and absent segment, and sorts scope names.
Rendering preserves the directive; SpiceDB export omits it. Invalid declarations
report `rebac.E029`; missing width says to add it. There is no unencoded mode
and no `encoding` object.

**Path rule.** A path is either `""` (allowed on any write; it holds only the
row itself), or `/` followed by the ancestors' segments and the row's own
segment. Each segment is exactly `width` zero-padded ASCII decimal digits
followed by `/`. A root's path is `/` plus its rendered segment. A negative
segment or one too wide is invalid. A nonempty path must equal
`(parent.path if parent_id is not None else "/") + render(segment)`.
Whenever there is a parent, every scope value must equal the parent's,
including NULL equal to NULL. A nonempty child cannot have an empty-path parent.
The path must fit the field's `max_length`. An auto-generated identity can be
inserted with an empty path and then materialized. Until then it grants only
its direct relations, so inherited create permission alone does not authorize
the later materialization. Allocate explicit identities or materialize under
`system_context()`/`sudo()` in the same transaction as the checked create.
The engine never derives or writes a path.

**Validation owner.** `ResolvedLineageBacking` owns the one predicate used by
writes and the adoption command. A failure raises
`rebac.errors.LineageValidationError`, both a `RebacError` and Django
`ValidationError`. This is a data constraint, with no permission decision;
it runs under actors, `sudo()`, `system_context()` and `REBAC_ENABLED=False`.
Assigned-instance validation locks stored rows before overlaying assigned values,
including collector proposals and the unchanged-value comparison. Saves and bulk
inserts also lock their parents. Post-update validation locks written rows and
their children, then their parents, and evaluates the predicate against locked
values. This also prevents stale snapshot validation under REPEATABLE READ:
MySQL uses current locking reads; PostgreSQL may raise a serialization failure.
Partial and deferred saves overlay only columns Django writes on the stored row.
A queryset update writes captured keys inside its owner transaction, gating
all batches before any write. Each batch holds at most `KEY_CHUNK` (5,000)
keys. Within the database alias's parameter limit, capped at 32,766, the
batch reserves the parameters of the queryset restricted to those keys.
This includes the key list and the lazy permission scope, which can bind
the same keys again. The library's update budget
also reserves assignment parameters and the CASE parameters for each
computed watched field. The `values` keyword supplies this internal budget
and is outside the public API. Validation runs once
after all batches, including the written rows and their unwritten children.
A partial subtree rewrite rolls back. Instance updates also
check surviving children inside the write transaction. An overlay equal to the
locked stored lineage columns skips parent locking and validation; ordinary full
saves do not serialize sibling edits on the parent. Collector field updates
validate the combined proposed parent and scope values; bulk inserts keep
stored parents ahead of pending rows when conflicts are ignored. A database constraint
(such as PostgreSQL's bounded character column) may reject the statement
before read-back with Django's database exception; it rolls back as well.
`check_save()` also propagates `LineageValidationError` for an invalid lineage;
it returns a verdict only for permission decisions. For early form/admin
shape validation, attach `LineageBinding(...).path_validator()` to the path
field's `validators`; the owned write still validates identity, parent and scope.
Raw fixtures, historical migration models, raw SQL and pre-adoption data remain
the application's responsibility.

Locks are ordered by primary key within each read, not globally across reads.
A write locks its row before its parent; a concurrent subtree move can lock the
parent before that row and deadlock. PostgreSQL aborts one transaction, so the
write fails closed. Callers must retry the whole transaction on deadlock or
serialization errors.

**Moves.** Every `update()` call must preserve the rule. Rewrite all subtree paths,
any changed scope, and the moved root's parent in one `update()` call, within the
application's transaction:

```python
from django.db.models import Case, F, Value, When
from django.db.models.functions import Concat, Substr

Model.objects.filter(path__startswith=old, drive=d).update(
    path=Concat(Value(new), Substr("path", len(old) + 1)),
    parent=Case(
        When(pk=moved.pk, then=Value(dest.pk)),
        default=F("parent"),
        output_field=Model._meta.get_field("parent").target_field,
    ),
)
```

There is no move helper. Separate parent and path calls are refused. The call
may emit several key-bounded UPDATEs and validates once after all of them.
The per-row Concat/Substr and Case expressions above give the same result in
every batch. An expression reading other rows through a subquery may observe
earlier batches; the validator decides whether its final state is valid.
Assignments to primary-key or resource-identity columns are refused, including
under bypass and disabled enforcement. An upsert of lineage columns is refused
when the database cannot return the affected keys.
`SET_NULL`, `SET_DEFAULT`, `SET()`, `DO_NOTHING` and database SET handlers
on parent or scope foreign keys receive `rebac.W020`. Owned ORM value updates
validate the combined proposed state and refuse inconsistent survivors;
database-side scope changes do not run lineage validation. `DB_CASCADE` is
collected and does not warn. `rebac.W021` applies only to explicit segments:
add scope/path uniqueness with NULL-equal semantics on a vendor that enforces
it. Only aliases the router allows to migrate the model are checked.
`unique_together` is honoured for nonnullable scopes; a UniqueConstraint
may be unconditional or use `condition=~Q(path="")`. With a unique identity
segment, canonical nonempty paths cannot duplicate. Explicit segments must
come from trusted allocation, never actor-chosen future identities: even a
unique constraint cannot prevent an actor squatting on a future segment.
Empty paths may repeat and hold only their own rows.

**Model fit.** `rebac.E009` requires owned default and base querysets
(`RebacQuerySet` or `TrackedQuerySet`), own-table path/parent/scope/segment columns,
a path field long enough for a root (`width + 2`), and an integer segment.
Numeric collations are refused: `check --database=<alias>` probes digit ordering
with Django ORM expressions, using the declared collation or database default.
An unavailable collation is reported separately. The probe preserves an open
transaction with a savepoint. No query runs in `ready()`.

**Reads.** A row holds itself and each row with a nonempty path that is a prefix
of its path and shares every scope value (NULL equal to NULL). An absent row
holds nothing. `lineage->base` equals `(base + parent->read)` on a canonical,
materialized tree whose scope is consistent. Empty paths deliberately narrow.
The statement uses holders and the rows below them, with a portable indexed
range and both Django's `startswith` and exact `Left`/`Length` prefix residual:
`holder.path <= row.path <= holder.path + "9" * (max_length - len(holder.path))`.
Each nullable scope column splits the joins into equality and NULL cases.
A plain `models.Index(fields=[*scope, "path"], name=...)` supports the range;
no index is added by the engine and consumer plans must be measured. There is
no self-referencing CTE and no permission depth bound; path length bounds depth.

**Preflight and public projection.** `check_new` includes the candidate itself,
its parent, and that parent's stored ancestors within the candidate's scope.
A supplied nonempty candidate path narrows these to its prefixes; an unresolved
path, parent or scope is unknown. `proposed_forward_relationships` supplies only
stored targets; a model's `proposed_relationships` must not supply the lineage.
The `backend().schema().get_definition()`, `FieldBinding`/`.backing`,
`Relation.allowed_subjects`, `queryset_filter`, `relation_dependencies`,
`proposed_forward_relationships` and `check_new` interfaces are unchanged.

**Write gate.** Path, scope, parent and segment are watched. Actor writes need
`write` on each changed row and on every stored row in its old and new subtree.
A save's proposed place overlays only written columns, including deferred saves.
Queryset expressions and `bulk_update` use the existing database projection:
Django computes the values, the gate decides them, and the write stores exactly
them. There is one permission gate; validation makes no second permission
decision. Base managers, proxies and multi-table children use the same owners.
Types with permissions but no literal `write` refuse backed-edge writes; types
without permissions have no backed-edge gate. Bypasses skip permission checks
while retaining validation. Tuple writes to lineage raise `SchemaError`.
Adopting lineage can make moves stricter than a simple parent FK, since every
affected descendant needs `write`. Protect path and scope with equivalent field
permissions when the parent has `write__parent`.

**Adoption.** Run `rebac lineage --check`, or before declaring the relation run
`rebac lineage storage/folder --binding='{"parent":"parent","path":"path","scope":["drive"],"width":12}' --check`.
The command uses the same rule, lists violations by type, and exits nonzero on
any violation. It enumerates each row's prefixes in Python and queries
`path__in=[...]` within scope, using the scope/path index. It never repairs data.


### Const-backed (synthetic) relations

A relation may instead be annotated with `// rebac:const=<id>` to resolve to one
fixed object id for *every* row of the declaring type, with no stored tuple and
no model column:

```zed
definition blog/post {
    relation admin: platform/role // rebac:const=admin
    permission read = owner + admin->member
}
```

Every `blog/post` behaves as if it held `#admin @ platform/role:admin`, so
`admin->member` is "is the actor a member of `platform/role:admin`?" — answered from
that one role's membership rows, never a per-post grant. This is the schema-level
"static relationship" SpiceDB never shipped (issues #346 / #1266); it is the
idiomatic way to express GCP-IAM's "a role bound at a scope covers every resource
under it" without a container object. It shares the field-backing constraints
(exactly one concrete subject type; no subject sets, wildcards, ids, caveats, or
expiration), parses to `ConstBinding` on `Relation.backing`, persists as
`{"kind": "const", "target_id": ...}`, and `rebac.E009` requires the declaring
type to have a Django model (the const *target* need not — it is typically a
virtual role namespace).

The additive object form restricts the edge to matching source rows:
`// rebac:const={"target_id":"public","filters":{"is_public":true}}`.
`ConstBinding(target_id: str, filters: tuple[tuple[str, Any], ...] = ())`
stores these predicates. Filters use the existing scalar backing grammar
(including false and null), and refer only to the declaring model’s local
concrete fields, with Django transforms/lookups. Inherited MTI columns requiring
a parent join and related-row traversals are rejected by `rebac.E009`, and so
is a filter on a database-generated column (below). The
`pk` alias resolves through `_meta.pk`, including MTI parent-link primary keys;
FK attnames may address their stored scalar values. Empty filters
are equivalent to a bare ID and retain its existing serialized and rendered form.
Nonempty filters persist under `filters` beside `kind` and `target_id`. Field
and constant bindings sort native filter tuples at construction so equality
agrees with deterministic rendering. Malformed source IDs select no rows for
field and filtered-constant checks; conversion belongs to the shared identity
helper.

Only source rows matching the filters carry the edge, including under exclusion
and through arrows. Filter columns are watched fields: updating one changes
the edge with no tuple write, and the update is gated as a backed-edge write.
Native `.zed` rendering retains the JSON directive
deterministically; SpiceDB export continues to omit backing metadata.

For **unfiltered** constants, resolution is fixed-target rather than per-row,
which has two consequences in
`LocalBackend`:

- **One predicate in the statement.** Because the target object is the same
  for every row, the constant arrow is an uncorrelated predicate inside the
  scope statement. Nothing is stored per resource, so new rows need nothing
  written for this constant. A
  resource-specific ban (`- banned`) is evaluated per row in the same
  statement.
- **SpiceDB projection is one tuple per source row.** Unlike field-backing's
  one-tuple-per-FK, a SpiceDB projector must materialize the synthetic
  edge for every row of the source type (or model it as a `parent`/`platform`
  hierarchy), since SpiceDB has no static-relationship primitive. The local
  synthesis stays free of that cost. See the per-kind table under
  [Backings are `LocalBackend`-only until the projector ships](#backings-are-localbackend-only-until-the-projector-ships).

---

## Architecture

```text
Your Django project
    └── RebacMixin / RebacPermission / @rebac_resource
          └── rebac.backend() → LocalBackend
                ├── check_access / has_access / check_bulk_permissions
                ├── accessible (enumerate) / held (check candidates)
                └── lookup_subjects / relationship writes
```

**Three layers, one boundary.** The schema (`.zed` files → `Schema*` tables → in-memory expression tree) is the contract. Application code obtains the local runtime through `rebac.backend()`, which lazily caches a `LocalBackend`. The schema and wire types remain SpiceDB-compatible.

**Where each integration hooks:**

| Surface | Hook | What it does |
|---|---|---|
| Django ORM | `RebacMixin` metaclass | Replaces `objects` with `RebacManager`; installs save/delete owners and explicit-sender cascade receivers; stamps actors during queryset materialisation. |
| DRF | `RebacIdentity` / `RebacPermission` (BasePermission) + `RebacFilterBackend` (BaseFilterBackend) | Authenticated actor installation; per-action permission checks; queryset scoping. |
| Celery | Explicit `actor_context()` / `.with_actor()` in the task | Carry a trusted actor reference from the producer. Automatic signal propagation is planned. |
| MCP (FastMCP) | `rebac.mcp.rebac_mcp_tool` decorator | Uses the ambient transport actor first; without one the configured resolver may supply an actor. The default resolver declines. Checks the target permission before running the body inside `actor_context`. See [proposal 0004](./proposals/0004-mcp-tool-integration.md). |
| GraphQL (strawberry) | `rebac.graphql.strawberry.RebacExtension` + `RebacChannelsConsumerMixin` | Opens evaluator/Zookie scopes per operation and per subscription emission. Use `require_permission` or actor-scoped querysets inside resolvers. |
| GraphQL (Strawberry-Django) | `rebac.graphql.strawberry_django.RebacDjangoOptimizerExtension` | Wraps Strawberry-Django's optimizer with REBAC-safe relation loading: guarded `select_related` for to-one paths and actor-scoped protected prefetches. |
| Plain Python | `@rebac_resource(type=..., id_attr=...)` | Registers the class as a known resource type for explicit `check_access()` calls. |

---

## Public API surface

```python
from rebac import (
    # Mixin and managers
    # RebacMixin.check_candidate(action, *, context=None, consistency=None) -> CheckResult
    RebacMixin, RebacTrackedMixin, RebacManager, RebacQuerySet,
    # RebacQuerySet and RebacManager expose scoped_for_write(reason=...) for stored snapshots.
    # RebacMixin, RebacQuerySet and RebacManager expose sudo_reason() for their own pin.
    TrackedManager, TrackedQuerySet,    # unscoped; own gated writes; the base for a declared base manager

    share_id_sets,                     # opt a plain SELECT root into shared permission CTEs

    # Decorators
    require_permission, rebac_resource, rebac_subject,
    schema_operation,                   # share a validated schema across a call and its nested checks

    # Backend interface
    LocalBackend,
    CheckResult, Consistency, Zookie,
    ObjectRef, SubjectRef, WildcardSubject, RelationshipTuple,
    CheckItem,                          # one item of check_bulk_permissions()

    # Errors
    PermissionDenied, MissingActorError, CaveatUnsupportedError,
    PermissionDepthExceeded, NoActorResolvedError, RelationshipReadError,
    NoActorError,                       # the base of every "no actor" error; catch this one

    # Actor types & resolution
    ActorLike,                          # SubjectRef | User | Group | AnonymousUser | <@rebac_subject-registered>
    current_actor, is_sudo, set_current_actor,
    current_sudo_reason,                # reason of the innermost ambient bypass, or None
    actor_context,                      # context-manager form, mirrors sudo()
    sudo,                               # request-path bypass; gated by REBAC_ALLOW_SUDO
    system_context,                     # framework-job bypass; NOT gated by REBAC_ALLOW_SUDO

    # Anonymous subject
    ANONYMOUS_ACTOR,                    # SubjectRef.of("auth/anonymous", "*") — default
    anonymous_actor,                    # callable form, reads REBAC_ANONYMOUS_TYPE at call time
    is_anonymous_actor,                 # predicate

    # Convenience helpers
    write_relationships, delete_relationships, delete_relationship, backend,
    relationship_rows,                  # yield lockable batches for exact tuple keys
    permission_expression, SubjectIdentity,  # lazy explicit-actor Boolean Django projection
    row_alias,                          # database for a read or write question about a row
    statement_keys,                     # primary keys selected for a queryset write, in key order
    by_key,                             # yield each key batch and the queryset restricted to it
    KEY_CHUNK,                          # maximum keys per batch

    # One transaction and one validation for a block of stored-schema writes
    schema_changes,

    # Preflight against not-yet-persisted resources (0.4+)
    check_new,

    # A check as the effective actor: the function form of require_permission;
    # an instance with a pinned actor or sudo answers as its own check_access
    check_permission,

    # What a polymorphic edge stores for a row, and the object it names
    generic_target, GenericTarget,

    # Composable resolvers (0.3.1+)
    chain_resolvers, bearer_token,

    # Identity and candidate projection shared with consumers (0.29+)
    model_identities,                   # the resource and subject identities of one model view
    user_subject_type,                  # the installed user model's subject type, no row needed
    proposed_forward_relationships,     # the create gate's field-backed candidate projection
    to_subject_ref, grant_subject_ref, to_object_ref,   # ActorLike / model -> SubjectRef / ObjectRef
    resource_id_attr, subject_id_attr,  # the identity attribute a model uses (Meta.rebac_id_attr or the setting)
    resolve_subjects,                   # the subjects of one relation on one resource

    # Async forms of the bypass blocks
    asudo, asystem_context,

    # Per-request evaluator and Zookie freshness
    PermissionEvaluator, evaluator_scope, current_evaluator,
    zookie_scope, current_zookie, record_zookie, effective_consistency,

    # Results, errors and enums
    PermissionResult, RebacError, SchemaError, FieldDenyMode,

    # Django auth integration
    RebacPermissionsMixin,              # Django permission-codename bridge for AUTH_USER_MODEL
    RebacObjectMeta,                    # the Meta carrier the metaclass reads (rebac_resource_type, ...)

    # Audit
    emit_audit_event, aemit_audit_event,

    # The MCP adapter, also importable from rebac.mcp
    rebac_mcp_tool, default_actor_resolver, get_mcp_actor_resolver,

    __version__,

    # Settings (advanced)
    app_settings,
)

from rebac.field_visibility import omitted_fields, redacted_fields        # fields redacted on a loaded instance
from rebac.relation_loading import relation_actor    # observe a queryset's related reader, not permission
from rebac.audit import AuditConfirmation           # callable confirming a committed bypass audit
from rebac.models import RelationshipRow, RelationshipRows  # one row (as_tuple) and its queryset
from rebac.models import active_relationship_model   # the selected Django model
from rebac.models import relationship_layout         # "denormalized" or "registry"
# Relationship.objects.referencing(identities) and RelationshipRegistry.objects.referencing(...):
# the stored tuples naming any of the identities, at either end (0.29+)

from rebac.drf    import RebacIdentity, RebacPermission, RebacFilterBackend
from rebac.mcp    import rebac_mcp_tool, default_actor_resolver, get_mcp_actor_resolver, metadata_actor_resolver
from rebac.schema import ParseError, parse_zed, validate_schema   # for tooling
from rebac.schema import Backing, LineageBinding   # backing kinds and path_validator()
from rebac.schema import Schema                    # definitions and get_definition(resource_type)
from rebac.schema import Definition                # resource_type, relations and permissions
from rebac.schema import Relation                  # name, allowed_subjects, backing and has_backing()
from rebac.schema import Permission                # name only, expression is opaque
from rebac.schema import find_relation              # named relation in a definition, or None
from rebac.schema import find_permission            # named permission in a definition, or None
from rebac.schema import field_gated_actions        # full field permission names for a verb
from rebac.schema import subject_allowed_by_relation  # match a subject and optional caveat name
from rebac.schema import permission_sources         # relations, arrows, built-ins and sub-permissions
from rebac.schema import relation_dependencies      # the candidate's own relations used by a permission
from rebac.schema import permissions_reaching_relation  # permissions that depend on a relation
from rebac.schema import permission_object_sources  # named objects in positive permission branches
from rebac.errors import LineageValidationError  # Django ValidationError and RebacError
from rebac.memberships import grant, revoke, members_of, containers_of   # direct `member` tuples
from rebac.roles  import grant, revoke, roles_of, members_of   # role-as-namespace helpers
from rebac.testing import install_schema, assert_decisions   # test helpers: a current schema; a decision table
from rebac.testing import count_scopes, scope_sizes  # observe or compare permission work
from rebac.testing import sweep                             # paired read checks
```

For an operation without a pinned actor, `is_sudo()` answers whether ambient
`sudo()` or `system_context()` is active; it does not account for pinned actor
precedence on a queryset or instance.

`current_sudo_reason()` returns the innermost block's reason, or `None` outside
a block. Leaving a nested block restores the previous reason. On a queryset
or mixin instance, `sudo_reason()` returns only its own pinned reason, or
`None`. Neither accessor resolves authority or emits an audit row. Use
`effective_actor()` to decide whether the writer bypasses. An explicit actor
can outrank an ambient bypass. Rebinding with `with_actor()`, instance
`unsudo()` and pickling clear the local reason.

`NoActorError` is the base of every error raised because no actor is in force,
so that a caller catches one type whichever surface reports it. It is never
raised itself. Its subclasses keep their names, their messages and their other
bases:

| Error | Raised by | Also caught as |
|---|---|---|
| `MissingActorError` | a scoped read or write that has no actor: querysets, instance checks and saves, cascaded deletes, guarded relation loading, backed-edge writes ([§ Three actor-resolution paths](#three-actor-resolution-paths)) | `RebacError` |
| `NoActorResolvedError` | `to_subject_ref()` for a value that is not a subject, and `check_permission()` / `@require_permission` with no actor in scope | `RebacError` |
| `rebac.errors.NoActorDenied` | `rebac_mcp_tool`, for a tool call with no actor | `PermissionDenied` (Django's too), `RebacError` |

`ActorMiddleware` starts requests with the anonymous actor and no sudo. DRF
identity hooks also install the anonymous actor when their resolver declines;
protected reads then apply the anonymous policy, in strict and non-strict mode.
A declined ordinary Django resolver and the Channels mixin can install no actor;
the first scoped read then raises `MissingActorError` in strict mode.

`rebac.testing.install_schema(schema, *, backend=None, using=None)` is the
supported way for a dependent project's tests to run against a schema of
their own. It installs `schema` (a parsed `Schema` or `.zed` text) as a manual
schema on `backend` (a new `LocalBackend` by default), makes that instance the
one `rebac.backend()` returns in this process, makes sure the
`SchemaGeneration` row exists on `using` (the relationship write alias by
default), and returns the backend. It builds nothing: permissions on `using`
are decided from the rows already stored.
`rebac.backends.reset_backend()` undoes it; call it in teardown.

`rebac.testing.assert_decisions(checks=(), accessible=())` asserts a decision
table against the active backend. Each `checks` row is `(subject, action,
resource, allowed)`: an `ActorLike`, an action, an `ObjectRef` or anything
`to_object_ref` resolves, and whether the check allows (a conditional answer
does not); the rows are decided in one `check_bulk_permissions` call. Each
`accessible` row is `(subject, action, resource_type, ids)`, where
`resource_type` is a type name or a resource model and `ids` is the complete
set `accessible` answers, as wire ids of that type, `ObjectRef`s or resource
instances, compared as `ObjectRef`s (another type's object never matches). It
raises one `AssertionError` that lists every row whose answer differs, with
the expected and the actual answer (a check's `PermissionResult`, so a
conditional answer reads as one). Tables are Python data; there is no file
format.

`rebac.schema_changes(using=None, *, allow_stale_overrides=False)` groups writes to stored schema rows
(`SchemaDefinition`, `SchemaRelation`, `SchemaPermission`, `SchemaCaveat`,
`SchemaOverride`). Each such write on its own locks the policy, publishes a
revision and validates the composed policy. Inside the block the writes share
one transaction on `using` (the relationship write alias by default) and the
policy lock is held until the block exits; the composed policy is validated
once, at the exit of the outermost block, and an exception rolls the writes
back. Blocks nest: an inner one joins the outer one. Set reach-loss confirmation
on the outermost block; nested blocks share its decision. It applies to the
stored schema of `LocalBackend`.

`rebac.memberships` owns direct `member`-tuple creation, exact identity
revocation and enumeration for any container type. `rebac.roles` composes it
and adds role-spec parsing and role hierarchy; both are first-class, semver-stable
public APIs.

Role `grant` forwards optional `caveat_name` and `caveat_context` to memberships;
role `revoke` removes the relationship identity regardless of caveat metadata. Its returned count, `memberships.revoke`, `roles.unimply` and CLI `revoke --strict` all use that identity. The retained `caveat_name` revoke argument and CLI `--caveat` option are deprecated and ignored, with a `DeprecationWarning` or CLI warning when non-empty; remove them from revoke calls.
`rebac.roles.is_role_type(resource_type)` recognises the role convention using
`ROLE_TYPE_SUFFIX`; SQL convention filters use the same constant.

`str(RelationshipTuple(...))` renders the canonical wire string
`<type>:<id>#<relation> @ <subject_type>:<id>[#<subject_relation>][ with <caveat>]`.
Relationship model strings and relationship audit targets use this renderer.

Everything else (`rebac._internal.*`) is private and may change in any minor release.

### Anonymous subject — built-in

The plugin ships **three** built-in subject types alongside what consumer
apps register via `@rebac_subject`:

| Subject type | Source | Constructed by |
|---|---|---|
| `auth/user` | maps onto `django.contrib.auth.User` | `to_subject_ref(user)` |
| `auth/group` | maps onto `django.contrib.auth.Group` | `to_subject_ref(group)` → `auth/group:<pk>#member` |
| `auth/anonymous` | the unauthenticated request | `anonymous_actor()` / `ANONYMOUS_ACTOR` |

The subject type for anonymous is configurable via
`REBAC_ANONYMOUS_TYPE` (default `"auth/anonymous"`). The canonical
anonymous SubjectRef is `(REBAC_ANONYMOUS_TYPE, "*")`.

Schemas can grant the singleton explicitly through the `anonymous` builtin,
or grant every concrete actor of its type through a wildcard relation:

```zed
// Wildcard subject on a relation type union
definition knowledge/note {
    relation public: auth/anonymous:*
    permission read = public + viewer
}

// Bare schema keyword in a permission expression
definition knowledge/page {
    permission read = anonymous + authenticated
}
```

`lookup_subjects()` lists `anonymous` as the canonical singleton `SubjectRef`,
and `authenticated` as a `WildcardSubject` for the requested type unless it is
`REBAC_ANONYMOUS_TYPE`. An ordinary stored wildcard is also a `WildcardSubject`.
`WildcardSubject(subject_type, excluded=frozenset())` validates a nonempty type
and a frozenset of nonempty concrete identities of that type (no `*` or suffix).
`covers(SubjectRef)` tests concrete membership and returns false for qualified,
wildcard or empty identities. `str(value)` is `T:*`, or `T:* - {T:a, T:b}` with
sorted exclusions. The class returned for `authenticated` also covers concrete
identities only; its point check additionally admits qualified actors, which
cannot be exhaustively enumerated from a type alone.
Each wildcard carries the identities excluded by the complete permission;
subject sets retain their relation suffix and are separate from that class.

The bare keyword `anonymous` matches only the canonical anonymous SubjectRef;
`auth/anonymous:*` as a relationship wildcard also matches other concrete IDs
of that type. The bare keyword `authenticated` matches any nonempty resolved
actor other than the exact singleton, including subject-set actors.

The default resolver (`rebac.actors.default_resolver`) returns
`anonymous_actor()` for any request whose `user.is_authenticated` is
False, so callers don't have to construct the anonymous subject by
hand. Django's `AnonymousUser` also resolves to it via
`to_subject_ref()`.

### `rebac.roles` — predefined-role helpers

A convention layer on top of `Relationship` for the GCP-style
"role-as-resource" pattern. Roles live as objects in `<namespace>/role`
resource types; grants are `Relationship` rows on those objects with
relation `member`. No new storage type, no schema syntax addition —
this module packages the recipe into four helpers so every consumer
doesn't reinvent it.

```python
from rebac.roles import grant, revoke, roles_of, members_of

grant(actor=alice,      role="storage/role:object_viewer")
grant(actor=eng_group,  role="storage/role:object_admin")

revoke(actor=alice,     role="storage/role:object_viewer")

list(roles_of(alice))                          # [ObjectRef("storage/role", "object_viewer"), ...]
list(members_of("storage/role:object_admin"))  # [SubjectRef(auth/group:eng#member), ...]
```

Each consumer addon ships one `definition <addon>/role { relation
member: ... }` block per addon, plus references to specific role objects
from its resource definitions:

```zed
definition storage/role {
    relation member: auth/user | auth/group#member
}

definition storage/file {
    relation viewer: auth/user
                   | auth/group#member
                   | storage/role:object_viewer#member
                   | storage/role:object_admin#member   // admin includes viewer

    permission read = viewer
}
```

A pinned-id `#member` allowed subject is a *grantable* subject, not an
implicit grant. Granting Alice `storage/role:object_viewer` lights up `read`
only on files carrying a per-file `viewer @ storage/role:object_viewer#member`
tuple; once that linking tuple exists, role-membership changes reach every
linked file with no further per-file rows, but the role grant alone opens
nothing (the local backend never synthesises the linking tuple). For a role
that must cover *every* row of a type with no per-resource tuple, use a
const-backed relation (see [Const-backed (synthetic) relations](#const-backed-synthetic-relations)) —
the one tuple-free canon for role reach. The recipes below describe where a
*written* tuple takes effect; none makes an allowed subject reach implicitly.

**Role hierarchy** is stock SpiceDB — three recipes, none of which require
engine changes:

| Recipe | When to use |
|---|---|
| **Type-union inclusion** | Fixed compile-time hierarchy. Add the narrower role's `:<id>#member` to the wider role's type union: `relation member: auth/user \| storage/role:object_admin#member`. The narrower-role members flow through to every role declaring this union entry. Best for universal-admin (`platform/role:admin#member`). |
| **Per-resource permission composition** | Per-resource viewer/editor/admin tiers. Each resource declares `permission read = viewer + editor + admin` so granting `object_admin` lights up read/write/delete automatically. Most explicit; grep-able. Default choice for CRUD-shape roles. |
| **Runtime-editable `includes` + `effective_member`** | Hierarchy editable at runtime without a schema PR. Roles declare `relation includes: <namespace>/role` + `permission effective_member = member + includes->effective_member`; resources hold a direct role object and arrow to `effective_member`. `rebac.roles.imply(parent=..., child=...)` writes the direct child-role tuple. `LocalBackend` follows the inclusion chain when the permission is read, up to `REBAC_DEPTH_LIMIT` levels (see [Recursion](#recursion)). |

Relationship subjects may name only relations, as required by SpiceDB's
[subject relation contract](https://authzed.com/docs/spicedb/concepts/schema#subject-relations);
they cannot name computed permissions. Consumers upgrading an earlier
``includes: role#effective_member`` experiment must change it to
``includes: role``, change ``member + includes`` to
``member + includes->effective_member``, and rewrite each stored implication
tuple from ``@role:<child>#effective_member`` to ``@role:<child>``. Resource
grants follow the same shape: store the role object in a relation and arrow
from the resource permission to the role's ``effective_member`` permission.
No automatic tuple migration is provided because stripping a subject suffix
without its matching schema rewrite would change authorization semantics.

Use a consumer-owned data migration over historical relationship models to
rewrite only the affected grants, preserving caveats, context and expiration.
If the old persisted schema prevents system checks from loading, run that
migration with Django's `migrate --skip-checks`, then synchronize the corrected
schema with `rebac --skip-checks sync` under the normal provenance rules.
Do not resume serving until the migrations, schema synchronization and ordinary
checks complete. The runtime rejects the incompatible shape throughout;
`--skip-checks` only bypasses management-command startup checks.

**System / framework roles** (migrations, asset loaders) use
`rebac.actors.sudo` / `system_context` — they are not modelled as
roles. `rebac.roles` is exclusively for actor-grantable roles.

### Universal-admin convention

The "I'm in every role" tier is expressed as **a single role object plus
a type-union entry in every other `<namespace>/role` definition**:

```zed
// Ship once in your framework's meta-addon
definition platform/role {
    relation member: auth/user | auth/group#member
}

// Every other addon's role:
definition storage/role {
    relation member: auth/user
                   | auth/group#member
                   | platform/role:admin#member   // the universal-admin entry
}

definition knowledge/role {
    relation member: auth/user
                   | auth/group#member
                   | platform/role:admin#member
}
```

Granting `rebac.roles.grant(actor=alice, role="platform/role:admin")` gives
alice membership in that role. Other role objects must link their `member`
relation to `platform/role:admin#member`; the type-union entry only permits
those linking tuples and does not create them. The `:admin#member` subject reference in the type union uses
the canonical SpiceDB `<type>:<id>#<relation>` syntax (supported by the
parser since v0.3.x).

The convention is opt-in: `REBAC_UNIVERSAL_ADMIN_ROLE` defaults to `None`.
Set it to your application's role reference (for example,
`"platform/role:admin"`) to enable `rebac.W004`, which warns when a role
definition omits that subject-set entry. The package assumes no consumer's
role namespace and creates no linking tuples. Each opted-in role object still
needs an explicit relationship to the admin subject set before membership
flows through it.

---

## Models

The models hold relationships, the schema baseline, provenance and overrides.
Registry, audit and schema-generation models support those surfaces. The
library has no table that holds a row per application row; the full list is
under [Tables](#tables).

### `Relationship` — Tier 3, the core REBAC store

```python
# rebac/models/relationship.py (sketch)
class Relationship(models.Model):
    resource_type             = models.CharField(max_length=64, db_index=True)
    resource_id               = models.CharField(max_length=64, db_index=True)
    relation                  = models.CharField(max_length=64, db_index=True)
    subject_type              = models.CharField(max_length=64, db_index=True)
    subject_id                = models.CharField(max_length=64, db_index=True)
    optional_subject_relation = models.CharField(max_length=64, blank=True)
    caveat_name               = models.CharField(max_length=64, blank=True)
    caveat_context            = models.JSONField(null=True, blank=True)
    caveat_key                = models.CharField(max_length=64, blank=True, editable=False)
    expires_at                = models.DateTimeField(null=True, blank=True, db_index=True)
    written_at_xid            = models.BigIntegerField(db_index=True)

    class Meta:
        indexes = [
            # Forward: "what subjects have <relation> on <resource>?"
            models.Index(fields=["resource_type", "resource_id", "relation"]),
            # Reverse: "what resources does <subject> have <relation> on?"
            models.Index(fields=["subject_type", "subject_id", "relation"]),
            # Subject-set traversal (group#member -> user)
            models.Index(fields=["subject_type", "subject_id", "optional_subject_relation"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "resource_type", "resource_id", "relation",
                    "subject_type", "subject_id", "optional_subject_relation",
                ],
                name="rebac_relationship_uniq",
            ),
        ]
```

**Frozen contract.** The shape mirrors `authzed.api.v1.Relationship` exactly. Renames are breaking. Indexes are critical (every permission statement that reads tuples uses them) and ship in the initial migration — never as a documentation step.

**Identity and TOUCH.** A relationship is identified by resource type/id, relation, subject type/id and optional subject relation. Caveat name, context and expiration are metadata. `write_relationships` replaces all three on an existing identity (SpiceDB TOUCH); a repeated identity in one batch raises `ValueError`. `delete_relationship` removes that identity regardless of caveat. The migration collapses old duplicates to the highest `written_at_xid` (highest primary key breaks ties) before dropping the old unique constraint and logs retained/deleted row IDs at WARNING. Full removed records, including caveat, context and expiration, are available only at DEBUG; store those logs securely. The retained row can narrow access; back up the database, stop relationship writers and schedule a maintenance window for the constraint locks. Writes refuse non-canonical model-backed resource and subject IDs under every setting, exempting wildcard subjects. Validation uses the relationship write alias for native integer bounds and bounds model discovery by distinct types in a batch.

**`caveat_key`.** A library-owned digest of the caveat name and the pinned context, empty for a tuple without a caveat. It is not part of the wire shape. Every supported write path writes it with the tuple, and statements select caveated tuples by it (see [Caveats](#caveats)).

**Swappability.** Not implemented, and no setting names the model: the relationship model is `rebac.Relationship`, or `rebac.RelationshipRegistry` under `REBAC_LOCAL_BACKEND_STORAGE = "registry"`.

**`written_at_xid` (Zookie equivalent).** Set by the backend on every relationship it writes, on every
database the same way: a number taken from the process's clock in nanoseconds and never repeated or
lowered within one backend (`LocalBackend._next_xid`). It is not a database transaction id, and no column
default computes it: a row written outside the library keeps `0`.

`Zookie` consistency tokens encode `f"{backend_kind}.{xid}"`. `LocalBackend` accepts only local tokens; tokens from a future remote adapter would require translation or draining.

**`expires_at`.** Mirrors SpiceDB's [`use expiration`](https://authzed.com/docs/spicedb/concepts/schema#use-expiration) feature (GA in v1.40+). Expired rows are evaluated as absent at check time. Automatic garbage collection is planned; no `rebac.gc` task is shipped.

### Storage modes

`LocalBackend` ships two storage shapes for the relationship table; the
active one is selected by `REBAC_LOCAL_BACKEND_STORAGE`:

| Mode | Backing model | Hot index width per entry | When to use |
|---|---|---|---|
| `"denormalized"` *(default, recommended)* | `Relationship` (the table above) | Four string columns plus relation | New and existing deployments; the layout retained in 1.0. |
| `"registry"` *(deprecated)* | `RelationshipRegistry` + `RebacResource` | Two integer FKs plus relation | Existing deployments migrating to denormalized; removed in 1.0. |

Both tables ship in migration `0002_rebac_resource.py` so an operator can
flip the setting without further schema changes. `rebac.models.active_relationship_model()`
returns whichever is active; engine code (`LocalBackend`, `rebac.relationships`,
`rebac.roles`) routes every read/write through that helper.

`rebac.models.relationship_layout()` returns `"denormalized"` or `"registry"`
for the same choice. A model with foreign keys to both layouts can select
the appropriate one without comparing model classes.

`rebac.relationship_rows(tuples, *, using=None)` yields one lockable queryset
per batch of distinct `RelationshipTuple.canonical_key()` values. Import
`RelationshipRows` from `rebac.models` for the queryset type and
`RelationshipRow` for a single model instance. Each batch selects only the
requested keys. It matches the wire strings exactly, including an empty subject
relation and an empty caveat name. A noncanonical spelling such as `01`
does not match `1`. Missing keys contribute no rows and empty input reads
nothing. The wildcard rules of `RelationshipFilter` apply only to filters.
The storage identity excludes the caveat, so a TOUCH that changes the
caveat replaces the old match. Context and expiration are stored metadata
and do not participate in the lookup. Each row's `as_tuple()` returns the
stored `RelationshipTuple`, including context (empty when absent) and
expiration. Even expired rows are visible to this bookkeeping read.

The lookup orders the input by the write owner's binary wire identity
and uses its snapshot limit of at most 200 tuples per batch. The selected
database's parameter limit can reduce that size. Empty input yields no
batches. Advancing the iterator selects candidate keys on `using` or the
read router's alias. Each queryset rechecks the exact wire values, including
`caveat_name`, when it runs. For locking, supply the write alias and consume
the batches in order inside its transaction, keeping their ordering intact.

```python
with transaction.atomic(using=alias):
    for rows in relationship_rows(grants, using=alias):
        for row in rows.select_for_update():
            record(row.as_tuple())
```

A bare `select_for_update()` locks only relationship rows. The query reads
registry endpoints without joining them into the lock and uses `of=("self",)`
where supported. PostgreSQL acquires locks in the same binary order as
`write_relationships()`. The InnoDB retry rule in [Writes](#writes) applies.

The wire shape — `RelationshipTuple` and the string kwargs to the active
manager — is invariant across modes. `RelationshipRegistry.objects.create(
resource_type="…", resource_id="…", relation="…", subject_type="…",
subject_id="…")` upserts the two `RebacResource` rows transparently. Reads
translate the four denormalized wire field names (`resource_type`,
`resource_id`, `subject_type`, `subject_id`) into FK-side lookups
(`resource_fk__resource_type`, etc.) at the QuerySet layer. The read boundary
covers filter/exclude/get kwargs, nested `Q(...)` objects, positional
`values()` / `values_list()` projections, and `order_by()` (including `-`
prefixes), so chained filters and natural Django projection code work without
consumer storage-mode branches.

For constant conjunctive endpoints, the registry read projection replaces the
wire type/id equalities with a complete unique-key FK probe. The probe's WHERE
conditions imply those equalities: both compare the same `RebacResource` columns
with the same collation. The unconditional `rebac_resource_uniq` constraint on
`RebacResource(resource_type, resource_id)`, shipped on every vendor in migration
0002, makes the single-row probe complete. Point reads supply their type and id
to this same projection and omit both implied rechecks. Disjunctions, negations
and endpoints without a constant complete key retain their checks.

Expression surfaces that cannot be translated without changing Django's query
semantics, such as `annotate(subject=F("subject_id"))`, fail early with
`RelationshipReadError` instead of leaking a raw `FieldError`. Use
`for_resource()`, `for_subject()`, `wire_values()`, `order_by_resource()`,
`order_by_subject()`, or the explicit registry FK path when writing
storage-mode-specific expressions.

Both concrete relationship models expose the same mode-agnostic query helper
surface on their manager/queryset: `for_resource(type, id)`,
`for_subject(type, id, optional_relation=None)`, `order_by_resource()`,
`order_by_subject()`, and `wire_values()`. The `wire_values()` projection
returns denormalized wire-shaped dicts (`resource_type`, `resource_id`,
`relation`, `subject_type`, `subject_id`, `optional_subject_relation`,
`caveat_name`) in both storage modes; registry mode projects through
`resource_fk` / `subject_fk` internally. `rebac.relationships.resolve_subjects`
is the inverse model lookup for `SubjectRef`s whose object type maps to a
registered Django model; unknown types and missing rows are omitted.
`@rebac_subject` model registration also supplies model/identity mapping for
permission read compilation and canonical subject-ID validation.

**Registry compatibility until 1.0.**

- Integer FKs make the endpoint keys smaller, but require identity lookups.
  Smaller indexes do not establish lower permission-query costs; use the
  denormalized layout. The [roadmap](./ROADMAP.md) removes registry in 1.0.
- FK cascade: when a Django row backed by `RebacMixin` is deleted, the
  `post_delete` signal handler drops the matching `RebacResource` row,
  and the FK CASCADE on `RelationshipRegistry` sweeps every tuple that
  referenced it. Denormalized mode deletes matching resource-side and
  subject-side tuples directly. Both paths use the deleted instance's Django
  database alias and participate in that alias's deletion transaction.
- Referential integrity: writes to `RelationshipRegistry` reference
  registered `(type, id)` pairs only — typos surface as constraint
  violations instead of orphan tuples that never match a check.

**Migration command.**

```bash
python manage.py rebac migrate-storage --to denormalized [--from registry] \
    [--database default] [--replace] [--batch 5000] [--dry-run]
```

Stop relationship writes and deletes before copying and keep them stopped until
all processes use the new setting. Copy before provisioning or loading grants
under the new layout. Both directions are supported. The destination must be
empty unless `--replace` explicitly authorizes deleting its rows. Replacement,
the complete copy and exact `dst_after == src_count` verification share one
transaction on `--database` (default: the active relationship model's write
alias). A failure rolls back the whole copy, including destination deletion.
`--dry-run` reports counts without writes; a non-empty destination still requires
`--replace`. An empty source cannot replace a populated destination: the command
refuses rather than deleting its grants. Intentional clearing uses the destination
model's explicit `.objects.using(alias).all().delete()` instead.

The source table is retained. After verifying the cutover and taking any required
backup, remove only its rows through the Django ORM: for registry to denormalized,
`RelationshipRegistry.objects.using("default").all().delete()`; for the reverse,
`Relationship.objects.using("default").all().delete()` (both imports are from
`rebac.models`; use the actual alias). Keep the migrated tables. Do not delete
`RebacResource` identities as a substitute for clearing the inactive tuple table.
`rebac.W022` remains until the inactive table is empty.

Storage checks honour Django's `databases` argument, including an empty list;
when it is `None` they fall back to the relationship models' routed read/write
aliases. Django 6.1 expands an omitted `run_checks` argument to every connection
before invoking registered checks. Pass `databases=["default"]` or `check
--database default` to limit that selection. REBAC commands explicitly pass their
`--database` or routed write alias to Django's startup checks, including
database-tagged checks, as `migrate` does.
An alias is inspected when the router permits the rebac app to migrate there or
routes a relationship model there, matching the app-level rule used by E025 in
0.42.3. `rebac.E031` refuses an empty configured relationship table beside a
populated alternate; its hint names `--database <alias>`. Each table gets one
existence query (`0` or `at least 1`, not a full count). Only a potential diagnostic
consults the migration plan. Pending rebac migrations, missing tables and
unavailable databases defer startup diagnostics. No I/O occurs in `ready()`.

A shared write guard also checks the configured table before the first
relationship write per process, layout and alias. It raises `ImproperlyConfigured`
with E031's text and remedy before anything is written when only the alternate
holds rows. Backend writes, public grants and owned model saves/bulk inserts all
use it. A successful two-probe result is cached; failed probes are not. It does
not depend on startup checks, so `migrate --skip-checks`, unchecked schema sync
and then install-tier grant writes cannot hide a layout mismatch. Historical
migration models and raw SQL remain outside these runtime owners.

`rebac.W022` warns that two populated tables may contain different grants: the
configured layout may be stale or partial. Only it is read. `rebac.W005` warns
that registry is removed in 1.0. Both hints describe a frozen-write cutover and
`--replace` for a stale destination. The storage-copy command brackets E031/W022
and stored E029/E016 together because copying does not require the policy; unrelated
checks still run. Repair storage first, then repair policy with `rebac sync`.

**A storage choice only.** This is purely a `LocalBackend` optimisation; the
wire shape of relationships is unchanged.

**Current status.** Both tables have shipped since 0.7.0. The default remains
`"denormalized"`; registry is deprecated and will be removed in 1.0.

### `SchemaDefinition` / `SchemaRelation` / `SchemaPermission` / `SchemaCaveat` — Tier 1 baseline

Loaded from each app's `permissions.zed` at sync time. Read lazily by `LocalBackend` into an in-memory expression tree.

```python
class SchemaDefinition(models.Model):
    resource_type = models.CharField(max_length=64, unique=True)   # "blog/post"

class SchemaRelation(models.Model):
    definition       = models.ForeignKey(SchemaDefinition, on_delete=models.CASCADE)
    name             = models.CharField(max_length=64)              # "owner"
    allowed_subjects = models.JSONField()                           # see below
    caveat           = models.CharField(max_length=64, blank=True)

    class Meta:
        unique_together = [("definition", "name")]

class SchemaPermission(models.Model):
    definition = models.ForeignKey(SchemaDefinition, on_delete=models.CASCADE)
    name       = models.CharField(max_length=64)                    # "read"
    expression = models.TextField()                                 # "owner + viewer + folder->read"

    class Meta:
        unique_together = [("definition", "name")]

class SchemaCaveat(models.Model):
    name       = models.CharField(max_length=64, unique=True)
    params     = models.JSONField()                                 # [{"name":"required","type":"int"}]
    expression = models.TextField()                                 # CEL source
```

`SchemaRelation.allowed_subjects` is a JSON array:

```json
[
  {"type": "auth/user"},
  {"type": "auth/group", "relation": "member"},
  {"type": "auth/user", "wildcard": true}
]
```

These rows are writable through their model instances and managers, including bulk writes. Their write owners serialize and validate policy changes and publish the policy revision. `schema_changes()` groups writes into one transaction. `manage.py rebac sync` populates the baseline; `SchemaOverride` rows supply Tier 2 deltas without changing baseline rows. Django admin presents baseline rows as read-only.

### `PackageManagedRecord` — Tier 1 provenance, the `noupdate` mechanism

Borrowed from Odoo 18's `ir.model.data`. Tracks which package shipped which schema row, with `noupdate` semantics that preserve admin edits across upgrades.

```python
class PackageManagedRecord(models.Model):
    package         = models.CharField(max_length=128)             # "blog"
    external_id     = models.CharField(max_length=255)             # "blog.post.read"
    schema_revision = models.PositiveIntegerField()                # from .zed header
    target_ct       = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    target_pk       = models.PositiveIntegerField()
    content_hash    = models.CharField(max_length=64)              # of source fragment
    no_update       = models.BooleanField(default=True)
    last_synced_at  = models.DateTimeField()

    class Meta:
        unique_together = [("package", "external_id")]
        indexes = [models.Index(fields=["target_ct", "target_pk"])]
```

The schema rows themselves stay clean. Provenance, hash-checking, and noupdate are one decoupled layer above. This is the lesson from Odoo's two decades of `ir.model.data`: by keying noupdate on the external id (provenance), upgrades can cleanly distinguish "package shipped a new version of a row" from "admin edited the row and we need to preserve their edit". `rebac sync` applies the first and keeps the second ([§ `sync` lifecycle](#sync-lifecycle)).

### `SchemaOverride` — Tier 2, runtime tweaks

`rebac.admin` registers the override and read-only REBAC models through
Django admin autodiscovery without a runtime generic-class shim.

```python
class SchemaOverride(models.Model):
    KIND_TIGHTEN  = "tighten"
    KIND_LOOSEN   = "loosen"
    KIND_DISABLE  = "disable"
    KIND_EXTEND   = "extend"
    KIND_RECAVEAT = "recaveat"

    kind        = models.CharField(max_length=16, choices=...)
    target_ct   = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    target_pk   = models.PositiveIntegerField()
    expression  = models.TextField()                                # zed-syntax fragment
    reason      = models.TextField()                                # required
    created_by  = models.ForeignKey(settings.AUTH_USER_MODEL,
                                     on_delete=models.SET_NULL, null=True)
    created_at  = models.DateTimeField(auto_now_add=True)
    expires_at  = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["target_ct", "target_pk"])]
```

Composition rule (applied when the effective schema is loaded):

```
effective_expr = (baseline_expr + extends) AND tightens
                                 minus disables
                                 with caveats merged from recaveats
```

An override is applicable when its target row exists and every name local to
its own expression exists in the target definition (including arrow sources).
Creating an active override, or re-activating one, with a missing target or local name raises
`SchemaError`. Expired overrides defer applicability validation until reactivation; malformed
expression syntax can still be refused during policy inspection.
The loader ignores such stored overrides and `rebac.W010` names
them. An arrow target missing on some or all subject types does **not** make an
override unapplicable: each missing arm contributes nothing, as in SpiceDB.
Partial restrictions keep applying on the types where their arrows resolve.

The policy-write owner protects `tighten`, `disable` and `recaveat` restrictions,
including expired rows: expiry suspends enforcement, but an administrator can
reactivate the row. Under the generation lock, the owner compares each override's
reach through the composed policy before and after the write. A lost
`(override id, type, name)` refuses with `SchemaError`, even when that name's row
remains stored. Named permissions, arrow targets and arrow sources use the shared
dispatch graph; per-name closures are memoized within each snapshot. The target's
identity is protected too. Already missing names do not become fresh losses;
an already-stale row's target can still be newly removed. Adding a subject type
without an arrow target does not remove existing reach.

`schema_changes(allow_stale_overrides=True)` explicitly confirms reach loss;
`rebac sync --allow-stale-overrides` maps to this same owner keyword. Deleting an
override or expiring it alone is always permitted. Editing its kind, target or
expression is intentional too: the old restriction is released and the new one
is validated for applicability, without protecting the edited row's old reach.
Other unchanged restrictions remain protected. An expired row remains guarded
against later policy changes: delete it or confirm before retiring its reach.
The loader owns stored-subject and backing decoding for the policy snapshot.
Malformed subjects raise `SchemaError` on reads. An uninspectable restriction
requires explicit confirmation for repair; it never silently becomes an empty
before-state. A forced repair sync can use the confirmation flag. Removing or
expiring an override remains possible even with corrupt reached subjects.

The same owner enforces SpiceDB's subject-type removal rule independently of
overrides: a declared subject shape cannot be removed while matching stored
relationships remain and no remaining shape covers them. Plain types, subject sets (including fixed ids), wildcards and caveat bindings are checked. Dropping `with expiration`
refuses while any expiring tuple remains, expired or not, reporting the total
and already-expired counts. This is intentionally stricter than SpiceDB: it
accepts removal when only expired tuples remain, then treats those tuples as
live. Requiring deletion first prevents different access after that migration.
Delete the expiring tuples or use `--prune-stale --yes`, which retires them while
preserving non-expiring tuples on the relation.
Removing an entire relation with stored tuples says `Cannot delete relation`.
For multi-type generic and single-type GenericForeignKey backings, removing a
type also counts declaring-model rows matching the old backing's filters and
content type, with a non-NULL object id (even a dangling target). Other kinds of
live backing are not counted by this type-removal guard. Adding any backing to
a stored relation refuses while stored tuples remain. The refusal names the
relation, shape where applicable, and count. No confirmation flag bypasses it:
delete or move the tuples, or clear/move generic pointers first, including within
the same owned transaction. `sync --prune-stale --yes` can retire a removed
relation's stored tuples, those of a relation gaining a backing, or expiring
tuples when expiration is removed; it never clears application pointers. Previously undeclared shapes do not block unrelated
writes. The owner reads tuples on their write router's alias and refuses a
policy change requiring these checks on a different alias or one that does not
host the relationship model.

These guards cover ordinary schema-model and queryset writers, `schema_changes()`
and shell calls through those owners. Historical data-migration models, raw SQL,
plain unowned querysets and `loaddata` bypass the owner and are outside these
guarantees. Ordinary schema-model queryset deletion does enter the owner.
Fixture loads still require a valid effective policy before serving.

#### Effective schema loading and generation

`LocalBackend` shares parsed effective-schema snapshots per database alias and
revision. Concurrent cold readers coordinate one load; revision reads and
schema loading run outside the process lock, which protects publication.
Only the latest revision per alias remains shared; in-flight operations may
retain their pinned tree. A racing load is retried before publication, and
override deadlines expire the composed snapshot.

On both entry to and exit from `override_settings`, the `setting_changed`
receiver invalidates loaded schemas only for settings used to load the
stored policy or resolve backing identities. Today these are the wire type
settings (`REBAC_TYPE_PREFIX`, `REBAC_USER_TYPE`, `REBAC_GROUP_TYPE`) and the
identity attributes (`REBAC_RESOURCE_ID_ATTR`, `REBAC_USER_ID_ATTR`). Other
REBAC settings and Django settings preserve the loaded tree and kept
statements. A read can reuse a statement when its compiler key still matches.
Policy writes invalidate loaded schemas independently of this receiver.

Schema reads use the alias selected by the `SchemaDefinition` router; component
and override reads stay on that alias. No schema queries run at startup.

`@schema_operation` pins the first validated stored schema per backend and
connection for a synchronous call and its nested checks, reusing an enclosing
operation and releasing its own scope on return or exception. Local invalidation
and override expiry still apply. The decorator makes no guarantee about how
often the stored revision is read inside a transaction.
It pins nothing for the body of a coroutine or generator function.

An operation pin is checked before querying the revision. Outside an evaluator,
a new operation reads the revision; a cold load reads it again after loading,
to avoid publishing a schema spanning a commit. The pin stores the revision.
Retry exhaustion uses one uncached load checked against the revision before
and after; a changing fallback fails closed.
Within a scope, repeated pinned schema reads and eligible evaluator-cache hits
issue no queries. There is no revision SELECT on each cache lookup.
SQL compiler creation and its first render are one operation too: lazy scope
preparation and render-time field guards share the validated snapshot. A bare
compiler keeps that operation's pin locally until its first render finishes
(including a failed render), without leaving an ambient operation open between
the calls. An enclosing operation takes precedence; later renders open a new
operation. With a warm schema, a bare lazy compile reads the revision once.
It must validate even without execution: callers can execute the returned SQL
directly. The policy validated at creation determines the row predicate and,
absent local invalidation or an enclosing operation with a newer snapshot,
the first render's field guards. A publication in another process between creation and
render is detected by the statement's revision fence: it returns no rows under
the old policy. Detecting that publication before rendering would require a
second revision read, including when the revision has not changed. A fresh
compile validates again; a later render that prepares nested scopes also reads
the revision again, without reusing the first render's pin.
The compiler holds pending scope state, not an instance-bound rendering method:
compiler extensions added after creation still participate in method resolution.
Cold loads retain the before/after validation described above. Compilation never
removes the policy fence or permits an unscoped statement.
A Django queryset materialization (`_fetch_all()`, `iterator()`) is one operation: its projected-field guards,
statement compilation and nested prefetches share the validated snapshot;
`aiterator()` validates per statement, as an async generator has no single
evaluation to scope. Outside
an evaluator, the next independent evaluation validates again. Writes and
transaction boundaries still invalidate its connection-local pin.

The five policy models (definitions, relations, permissions, caveats and
overrides) own writes through their shared model/queryset, including base-manager
and reverse-relation bulk writes. An owner locks the `SchemaGeneration` row
before policy reads or writes, creating it when absent, publishes a fresh
`SchemaGeneration.revision` in the same transaction
(`SchemaGeneration.objects.advance(using=...)`), and validates the composed
policy once when the outermost owner exits (see [Writes](#writes)). A deletion
receiver covers cascades originating outside these owners. Conflict-ignoring
and upserting policy bulk creates are refused. Raw SQL policy writes bypass
the lock, the validation and the revision: a process keeps its cached policy
until a supported policy write or `rebac sync` publishes a revision.

Revision tokens are fresh identities, not rollback-reusable counters. Their
visibility follows database isolation, and they never enter deterministic
schema output. Same-process schema writes evict shared snapshots. A missing
generation row is created by the next supported policy write or sync without
restarting the backend; there is no sticky degraded mode. Before any policy
is published the revision is empty, every permission statement is fenced out
and reads are closed (see
[Kept statements and the policy fence](#kept-statements-and-the-policy-fence)).
Apply migrations and run `rebac sync` before serving. Migration `0009`
creates the generation row with an empty revision.

An upgrade that renames or retires a type, or moves a column a relation is
backed by, leaves the stored policy behind the installed code until that
sync. The system checks do not stop the upgrade in between: a backed
relation the last sync wrote, which the apps no longer declare as it is
stored, is reported as the warning `rebac.W016`, and what the apps declare
in its place is checked instead, so `makemigrations` and `migrate` run before
the sync. Evaluation stays strict meanwhile: the stored policy is the one in
force, and a read that reaches such a relation raises `SchemaError`.

Every explicit sync publishes a fresh revision, an unchanged sync included.
`sync --check` is read-only.

Evaluator invalidation clears schema pins, including on subscription emissions;
an unchanged revision can reuse the shared parsed tree. An evaluator scope
retains its policy snapshot across autocommit permission operations until it
is invalidated or exits. Inside an atomic block each permission operation reads
the schema revision once and pins the snapshot for that operation only: Django
exposes no rollback notification, so a pin reused across operations could keep
a revision rolled back between them. Such an operation also discards the
evaluator's earlier pin, so the next autocommit operation validates the
revision once before reusing it. The answer caches already decline inside
transactions. Supported policy writes evict the shared snapshot. Backing rows
are never stored in schema snapshots; statements read them when they run.

The decision cache keeps no answer about a resource type some decision of
which reads a model column (`live_backed_resource_types`). Expiring relationships
bypass caching; override deadlines refresh the schema generation so a cached
grant cannot outlive its validity.
Eligible hits cost zero queries. See [PermissionEvaluator](#permissionevaluator--per-request-check-cache).
An in-flight scoped snapshot is intentional; another process's schema commit
appears at the next scope or invalidation boundary. A zero-query cache hit
cannot independently observe another process's commit.

An override is active while `expires_at` is null or strictly later than the
evaluation time. The composed schema refreshes at the earliest active deadline,
and grant expiry and site deadlines take effect at SQL execution. Manually installed
schemas have no database override lifecycle.

`django-zed-rebac` ships a Django admin form for `SchemaOverride`. Downstream frameworks may add GraphQL CRUD on top.

### `PermissionAuditEvent` — append-only audit

```python
class PermissionAuditEvent(models.Model):
    KIND_RELATIONSHIP_GRANT  = "rel.grant"
    KIND_RELATIONSHIP_REVOKE = "rel.revoke"
    KIND_OVERRIDE_CREATE     = "override.create"
    KIND_OVERRIDE_DELETE     = "override.delete"
    KIND_OVERRIDE_UPDATE     = "override.update"
    KIND_SCHEMA_SYNC         = "schema.sync"
    KIND_SUDO_BYPASS         = "sudo.bypass"

    kind               = models.CharField(max_length=32, choices=...)
    actor_subject_type = models.CharField(max_length=64)
    actor_subject_id   = models.CharField(max_length=64)
    actor_subject_relation = models.CharField(max_length=64, blank=True)
    origin_subject_type = models.CharField(max_length=64, blank=True)
    origin_subject_id = models.CharField(max_length=64, blank=True)
    origin_subject_relation = models.CharField(max_length=64, blank=True)
    target_repr        = models.CharField(max_length=512)
    before             = models.JSONField(null=True)
    after              = models.JSONField(null=True)
    reason             = models.TextField(blank=True)
    occurred_at        = models.DateTimeField(auto_now_add=True, db_index=True)
```

**The master audit switch is `REBAC_AUDIT_ENABLED = True`.** Setting it to
`False` disables the entire library audit trail, including explicit calls to
`emit_audit_event` and `aemit_audit_event`. It overrides both
`REBAC_AUDIT_BYPASSES` and `REBAC_AUDIT_DENIALS`; `rebac.W019` names each
enabled specific switch that has no effect while the master is off.
No audit statement or audit-only metadata capture runs while disabled. Cleanup,
prune and relationship deletes still lock rows in binary identity order, project
only their primary keys, and delete those captured keys in bounded batches. TOUCH
retains its exact matching and ordered relationship locks but captures no audit
before/after payload. Permission decisions, write
gates, save signals, policy validation and publication are unchanged. Existing
rows are untouched, and audit routing check `rebac.E030` does not apply while off.
Each operation reads the switch once through the settings proxy before preparing
its audit data, and carries that decision through emission. Stored policy writes
share the outermost write owner's decision, including a `schema_changes()` block.
Changing the setting during a save therefore cannot turn an update into an audit
create or leave a partial audit. The next operation reads the current value.
A deferred emission makes a fresh decision at commit; disabling it before commit
suppresses a queued row. An emission made while off is not queued for later.
The audit guarantees below apply with this master switch enabled.

Every row records the actor the action was decided for and the ambient origin,
including subject relations. An absent actor or origin is stored as empty strings;
older rows have empty origin fields because their origin cannot be recovered.
Audit writes use the `PermissionAuditEvent` write router. `using=` names the owning transaction, and must equal that router alias: otherwise the emitter raises `ImproperlyConfigured` before writing. Transactional relationship, cleanup and policy audits require co-location with their owner; `rebac.E030` reports incompatible routing or migration exclusion. Migration routing is checked at startup, never during an audit emit. Each batch resolves its audit alias once and uses bounded bulk inserts. Relationship snapshots lock only the relationship rows, not joined registry identities. This is not a cross-database transaction protocol.
**Identity collations.** Wire type, id, relation and caveat name spellings are sensitive to
case, accents and trailing spaces in both layouts: `CaseX`, `casex` and
`CaseX ` identify different resources and subjects. Migration 0014 changes the
six wire identity columns on `Relationship`, `relation` and
`optional_subject_relation` on `RelationshipRegistry`, and `resource_type` and
`resource_id` on `RebacResource` to `utf8mb4_0900_bin` on MySQL or
`utf8mb4_nopad_bin` on MariaDB. These are NO PAD binary collations. It issues
one combined `ALTER TABLE` per table, using historical field types, and changes
no model/migration state. Other vendors are unchanged; reversing it retains
the collations. Each MySQL collation change copies the table and blocks writes;
see the [0.42.3 upgrade instructions](../CHANGELOG.md#0423--2026-12-08) for the
three statements, maintenance planning and applying them with an online
schema-change tool.

Migration 0015 applies the same collation to `caveat_name` on each
relationship table through Django's schema editor. This makes the seventh
lookup component exact, including case, accents and trailing spaces, while
the six-column storage identity stays unchanged. Plan for two more table
copies on MySQL. Other vendors and the portable model state are unchanged.

`rebac.E025` checks actual column collations, even without a stored policy.
It reads each distinct collation's character set from
`information_schema.COLLATIONS`, then asks the server whether `'a'` equals
`'a '` under that collation. Both strings are converted to its character set;
character-set and collation identifiers are quoted. The same comparison is
used on MySQL and MariaDB: inequality means NO PAD. Only NO PAD binary
collations pass. MariaDB remains untested. Requested database aliases are checked
only for models routed there for reads/writes or whose rebac app can migrate
there. With no explicit aliases, the check selects the routed read/write
aliases. E025 and migrations 0014 and 0015 use `router.allow_migrate(alias, "rebac")`, without
model hints. On a migratable alias E025 defers each check until the migration
that owns its column is applied, so plain
`manage.py migrate rebac --database <alias>` runs with startup checks enabled.
Missing tables await their initial migration. After the relevant migration, or on an
alias migrations cannot reach, unsafe columns produce E025 with exact repair
statements to apply where the schema is managed: one ALTER per affected table,
covering only its unsafe identity columns. Inspection must finish before any
repair statements are suggested; a database inspection error gives a retry
hint without DDL. Verify with `manage.py check --database <alias>`.
Consumer-owned text columns still follow
the W009 collation rule.

On PostgreSQL, the write owner first locks all existing tuples in binary wire-identity order,
in batches of at most 100, before any insert or registry upsert. Each batch
selects bounded native rows through complete-key probes and orders their stored
wire identities under the same binary collation as cleanup and revoke. On
PostgreSQL, an ordered input with an explicit batch limit is followed by scalar
primary-key row locks; the limit prevents locking projections from moving below
the sort. A flat primary-key membership selection can still scan the entire
outer relationship table at zero estimates, so it cannot own this lock pass. This
serializes overlapping batches even when a new tuple sorts before their shared
existing row. SQLite has no row locks and omits this lock-only pass. MySQL and
MariaDB use the same ordered capture, but InnoDB locks in scan order before a
possible filesort: binary lock acquisition order is guaranteed only on PostgreSQL.
Applications on InnoDB must retry transactions chosen as deadlock victims.
With InnoDB deadlock detection enabled (the default), a two-writer
TOUCH/delete race selects at most one transaction as a deadlock
victim (error 1213); its relationship and audit writes roll back together.
Retry the unit of work against current state. A final delete converges to no
relationships and one revoke per removed tuple, without duplicate victim audits.
Django's default READ COMMITTED avoids gap locks; REPEATABLE READ can also lock
gaps for absent identities.
After registry upserts, the per-tuple read runs again: it must see tuples another
writer committed while the initial pass waited. Stored before-values come from
this read. For an already locked tuple, its transaction-local primary key gives
a cheaper fresh lookup; its complete native identity is checked again. A miss or
changed identity falls back to the complete-key probe. No row values are reused:
saves and consumer hooks still run between those per-tuple reads and may replace
a later row.
PostgreSQL probes use equal lower/upper bounds on the complete native key,
prefixed by `Length(relation)`. This redundant expression changes no identity
comparison but excludes partial read/FK index ranges. `LIMIT 1` is load-bearing:
PostgreSQL estimates row-range selectivity from the length prefix, so the limit
makes the complete capture index attractive over a broad bitmap walk.
Migration 0013 adds the capture indexes while retaining existing uniqueness and
read/FK indexes. SQLite uses complete unique-key equalities instead. On databases
where Django's `allow_sliced_subqueries_with_in` is false (MySQL and MariaDB),
complete unique-key probes used in `IN` omit the redundant limit; this also
applies to registry endpoint membership probes. Scalar equality probes retain
their slice, which MySQL permits in scalar comparisons. This avoids error 1235
without changing PostgreSQL or SQLite statements. MariaDB uses its binary collation and omits unsupported
`FOR UPDATE OF`; it is not tested in CI.
MySQL identity captures select disjunctions of complete native unique keys;
point probes use those same equalities. This avoids self-subquery scans of
unrelated relationship rows, without promising binary lock acquisition order.
The owner prepares the resolved columns, bounds and ordering once per operation
or batch, then binds fresh keys. It retains transaction-local identity keys,
never row metadata or compiled SQL.
After saves and signals, bounded batches reload stored after-values using the
backend's already resolved registry identities. PostgreSQL retains bounded
native UNION arms because the outer PK membership shape can scan broadly;
SQLite uses indexed PK membership with scalar complete-key probes. The shared
wire projection reads endpoint metadata through scalar primary-key lookups and
uses normal Django field converters. Returned full wire identities are rechecked
against the requested identities; the two ends are never independent IN lists.
The probe's ORDER BY stays unresolved until Django binds its query alias;
pre-resolving that ordering would accidentally correlate a nested probe to its
outer table. Registry reference resolution uses complete type/id scalar probes on
PostgreSQL and factored unique-key equalities on SQLite, returning actual stored
identity spelling in both cases. Registry ids never determine lock order.
Revoke and cleanup retain their binary ordered captures, locking only
relationship rows. Their wire metadata uses scalar primary-key lookups, avoiding
joined identity-table scans. Partial type/id filters use scalar or existential
registry lookups; they do not introduce metadata joins into the capture.
Caveat-instance preparation and residual candidate reads use the same
layout-owned identity-probe projection:
registry wire fields are scalar primary-key lookups from each tuple, so empty-table
estimates cannot turn its disjunctions into repeated scans of the identity table.
Recursive frontier joins keep their separate indexed entering-edge projection.
On PostgreSQL, both bounds also read resource metadata through scalar
primary-key probes, so zero estimates cannot put an identity-table scan inside
each edge. Native subject, relation and qualifier predicates still bound the hop.
The expiry test stays dependent on the frontier too: empty estimates must not
drive a deep chain from the expiry index's broad NULL range.
Denials and pinned instance bypasses preserve their decided actor while recording the ambient actor as origin. A queryset `sudo()` clears its earlier actor pin, so its bypass is attributed to the ambient actor; instance `sudo()` retains its pinned actor. Public audit emitters default an omitted origin to the ambient actor.

Audited entry points are the top-level relationship write/delete helpers,
identity cleanup after model deletion, `sync --prune-stale` tuple retirement,
SchemaOverride create/update/delete (including queryset update and bulk_update),
and, with `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`, effective public bypasses. Override events contain stored before/after values.
Policy model managers emit one `schema.sync` event per changed outer write-owner
transaction, including a `schema_changes()` block. `rebac sync` emits one such row
when it changes policy, none for `--check` or an unchanged sync. These events are
written inside the policy transaction and roll back with it. Backend relationship
methods and direct relationship model writes are low-level, unaudited entry points;
use the top-level helpers for an audit trail. Top-level relationship helpers write audit rows inside the relationship transaction, so an audit failure rolls back the mutation. TOUCH records the stored before/after caveat name, context and expiration; revoke records the removed metadata. Cleanup captures both identities in one query and inserts audit events in bounded batches.
**Bypass rows are opt-in.** `REBAC_AUDIT_BYPASSES = False` (the default)
suppresses library-generated `sudo.bypass` rows for every public bypass, including
sync/async blocks, queryset and instance bypasses, embedded/captured bypasses and
middleware superuser elevation. It adds no audit statement and changes no
permission, reason requirement or `REBAC_ALLOW_SUDO` gate. Other audit kinds,
`REBAC_AUDIT_DENIALS` and explicit public audit emissions retain their own rules.
The setting is consulted whenever a bypass would emit a row, through the normal
settings proxy, rather than frozen at startup. An off use does not count as an
audited use; enabling it later allows the same entry to write its first row.
Existing rows are untouched. Deployments own retention and may prune old bypass
rows, for example
`PermissionAuditEvent.objects.filter(kind="sudo.bypass", occurred_at__lt=cutoff).delete()`.

With `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`, queryset bypasses are audited at the first evaluation or write of any
queryset derived from the `sudo()`, `system_context()` or `scoped_for_write()` call, once per actor
and evaluator scope; instance bypasses at the first validation, check or write
under the same actor and evaluator-scope rule. Block bypasses emit at entry,
once per bypass. A transactional bypass audit registers a callable
`rebac.audit.AuditConfirmation` with Django's `on_commit()`. Consumers
can identify this callback with `isinstance()`. It only confirms that the
existing audit row committed. Rollback discards it with the row.
A bypass queryset embedded in an expression (`Exists`, `Subquery`, a
`pk__in=` lookup) is audited once per entry and reason when its enclosing
statement executes. Building the expression runs no query and writes no row,
so an annotation built at import time does not touch the database during app
initialisation. See [Bypass audit granularity](#with_actor-vs-sudo--distinct-verbs)
for compilation, failed statements, and Django query classes without an
execution hook.
Engine-internal captures use a private non-audited path. An audit row is durable
only when its enclosing transaction commits. The library appends; deployments may prune.

**Denied writes.** With `REBAC_AUDIT_ENABLED = REBAC_AUDIT_DENIALS = True`, a write that a gate
refuses also leaves one row: a save (the one `get_or_create()` or
`update_or_create()` makes too), a delete, a queryset `update()`, `delete()`,
`bulk_update()` or `bulk_create()`, and a many-to-many manager's `add()`,
`remove()`, `clear()` or `set()`. The row is built from what the refusal
carries, never from its message: `PermissionDenied.actor`, `.action` and
`.resource`, which the write gates set. `kind` is `rel.revoke` for a refused
`delete` and `rel.grant` for any other action, `target_repr` is
`<resource>#<action>`, and `reason` is
`denied: <actor> cannot <action> <resource>`. The action is the permission
that was asked: `write__title` for a field's gate, `read__body` for a write
whose expression reads a hidden field. The resource is the row that was
refused: the row a cascade stopped at, not the row the delete started from;
the declaring resource of a backed edge; and for a queryset write that refuses
several rows, the first of them by id (compared as text). Where no single row
was refused it is the type with the empty id (`blog/post:`): a create, and a
statement refused for its filter, its expression or an edge it would move. A
refused statement leaves one row however many rows it matched, and the audit
reads and writes nothing per row.

The row is written once, by the outermost write in progress, after that
write's own transaction has rolled back, so it is not lost with the rollback;
a write refused inside another (a receiver's save, a batch of `bulk_update()`)
is recorded against its own row, there. The row follows any transaction the
caller still holds open, and a caller's transaction that the refusal has
already marked for rollback receives none. A write is inside another only on
the thread that started it (and, where an asyncio task started it, in that
task): work a receiver hands to another thread or task writes its own rows.
Writes that follow each other, or run side by side, each leave their row,
also when the application raises one `PermissionDenied` instance for all of
them. A refusal that passes a write on its way out of a write inside it, or
of a worker that write started, adds no row there. Neither does the same
instance raised again by that outer write after the caller caught it: the
two cannot be told apart.
That holds for a write run on another thread only when the thread carries
the caller's context (`contextvars.copy_context().run`, or asgiref's
`sync_to_async`). A thread started without it has no link to the write that
waits for it: a refusal which that write re-raises, as a receiver calling
`pool.submit(row.save).result()` does, may be recorded twice, once by each.
Inside a transaction the caller holds open (an atomic block, or autocommit
off), the row is inserted under a savepoint, so an insert that fails (the
audit table is missing, the connection is lost) leaves that transaction
usable. The failure replaces the refusal that is leaving the write with the
database's error. Where no refusal is leaving, because the write was applied
or is failing for another reason, it is logged on `rebac.audit` and nothing
is raised. Not audited:

- a `PermissionDenied` that does not carry all three values (one the
  application raises without them), and a denial inside `check_save()`;
- a refused read;
- a statement-level refusal on a model that is no resource (a tracked backing
  model's bulk write whose value cannot be resolved): there is no type to
  name;
- a refusal inside a reverse foreign-key or generic-relation manager's
  `set()`, or its `add()`, `remove()` or `clear()` with `bulk=False`: Django
  runs these in a block of its own that takes no savepoint, and the row is
  rolled back with it;
- a refused save or delete of a model that only the library's signal
  receivers gate (the configured User and Group models, a model in
  `REBAC_TRACKED_MODELS`): the refusal is raised inside Django's own save or
  delete, which no owner of the library wraps.

---

## Settings catalog

All settings prefixed `REBAC_`. No nested dict. Read via the public `app_settings` object.

| Setting | Default | Type | Purpose |
|---|---|---|---|
| `REBAC_BACKEND` | `"local"` | `"local"` | Select the local runtime; other values fail the system check. |
| `REBAC_LOCAL_BACKEND_STORAGE` | `"denormalized"` | `"denormalized"` \| `"registry"` | LocalBackend relationship storage shape. Denormalized is recommended; registry uses `RelationshipRegistry` + `RebacResource` and is removed in 1.0 (`rebac.W005`). An empty configured table beside a populated alternate is a startup error (`rebac.E031`); two populated tables warn (`rebac.W022`). Exactly one of the two strings: any other value raises `ImproperlyConfigured` at every query, since after a cutover the other table is a stale copy (`rebac.E006`). |
| `REBAC_LOCAL_BACKEND_REGISTRY_BATCH_SIZE` | `5000` | `int` | Batch size for `python manage.py rebac migrate-storage`. |
| `REBAC_SCHEMA_DIR` | `BASE_DIR / "rebac"` | `Path` \| `str` \| `None` | Where `build-zed` writes `effective.zed`. |
| `REBAC_DEPTH_LIMIT` | `8` | `int` | Bound on a recursive permission other than stored subject-set membership (nested groups, followed to a fixed point), and the cap on the permission walker (`check_new`). Within the bound a point check answers; one that cannot be decided within it raises `PermissionDepthExceeded`; a queryset scope includes only rows provable within it. Choose it to cover the deepest recursive chain in the data. A finite recursive CTE carries the depth as a column; where recursion falls back to nested SQL, statement size grows linearly with the bound. See [Recursion](#recursion). |
| `REBAC_TRACKED_MODELS` | `[]` | `list[str]` \| `tuple[str, ...]` | Third-party backing models (`"app_label.ModelName"`), gated by explicit-sender receivers. User and Group are automatically tracked. |
| `REBAC_STRICT_MODE` | `True` | `bool` | If `True`, queryset construction without an actor (and not in `sudo()`) raises `MissingActorError`. **Production default.** |
| `REBAC_REQUIRE_SUDO_REASON` | `True` | `bool` | If `True`, `sudo()` calls without a `reason=...` raise. |
| `REBAC_ALLOW_SUDO` | `True` | `bool` | Globally disable the request-path `sudo()` bypass. Strict tenants set `False`. **Does NOT gate `system_context()`** — framework-owned jobs (migrations, fixture seeders, asset loaders) must still be able to bypass even on strict tenants; the two surfaces are deliberately split. With `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`, each block-scoped `system_context()` entry emits a `KIND_SUDO_BYPASS` row, as block-scoped `sudo()` does. |
| `REBAC_AUTHENTICATION_MIDDLEWARE` | `"django.contrib.auth.middleware.AuthenticationMiddleware"` | `str` | Middleware path that populates `request.user`. `rebac.middleware.ActorMiddleware` must appear after this path. Frameworks that replace Django's stock auth middleware set this to their canonical middleware. |
| `REBAC_ACTOR_RESOLVER` | `"rebac.actors.default_resolver"` | `str` | Dotted-path callable that resolves `request → SubjectRef`. Override for custom identity layers (e.g., agent grants). |
| `REBAC_MCP_ACTOR_RESOLVER` | `"rebac.mcp.default_actor_resolver"` | `str` | Dotted-path callable `Context → SubjectRef | None`, consulted only without an ambient transport actor. The default declines. `rebac.mcp.metadata_actor_resolver` is an explicit opt-in for server-authenticated metadata. |
| `REBAC_TYPE_PREFIX` | `""` | `str` \| `None` | Optional prefix for all generated resource types (multi-tenant SaaS). |
| `REBAC_SUPERUSER_BYPASS` | `True` | `bool` | If `True`, active superusers short-circuit `has_perm`; `ActorMiddleware` opens `sudo("superuser-bypass")` only when the resolver returns that user's own subject. Each elevated request emits a `KIND_SUDO_BYPASS` row only with `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`. The middleware bypass is suppressed when `REBAC_ALLOW_SUDO = False`; the `has_perm` superuser short-circuit is not. `system_context()` is also unaffected. Strict tenants set this to `False`. |
| `REBAC_USER_TYPE` | `"auth/user"` | `str` | Subject type of the installed user model when that model declares no `rebac_resource_type` of its own; `user_subject_type()` applies `REBAC_TYPE_PREFIX`. |
| `REBAC_GROUP_TYPE` | `"auth/group"` | `str` | Subject type of `django.contrib.auth.models.Group` instances passed as actors. |
| `REBAC_ANONYMOUS_TYPE` | `"auth/anonymous"` | `str` | Subject type of the anonymous actor (`anonymous_actor()`, the `anonymous` schema keyword, the `auth/anonymous:*` wildcard). |
| `REBAC_UNIVERSAL_ADMIN_ROLE` | `None` | `str \| None` | An application-owned role reference (`<namespace>/role:<name>`) that every role definition is expected to admit as a member; `rebac.W004` names a role definition that does not. The setting grants nothing: its members hold what the policy's relations and the role's membership rows give them. Opt-in; the engine assumes no consumer namespace. |
| `REBAC_RESOURCE_ID_ATTR` | `"pk"` | `str` | Attribute read as a resource's identity when a model sets no `Meta.rebac_id_attr`; consumers with public ids (sqid, slug) flip it globally. |
| `REBAC_USER_ID_ATTR` | `"pk"` | `str` | The same for the actor side of `to_subject_ref()` on `User` / `Group` instances; `Meta.rebac_id_attr` still wins. |
| `REBAC_AUDIT_ENABLED` | `True` | `bool` | Master switch for every audit row, including explicit public emissions. False skips audit-only capture and writes, overrides both specific switches, and suppresses `rebac.E030`; contradictory specific switches report `rebac.W019`. Read once per owning operation and again for a deferred commit callback. Malformed values read as True and report `rebac.E028`. Existing rows and permission enforcement are unchanged. |
| `REBAC_AUDIT_BYPASSES` | `False` | `bool` | Opt in to library-generated `sudo.bypass` rows at every bypass entry point. Read when a row would be emitted; off adds no audit statement and changes no bypass authority, reason requirement or other audit kind. Existing rows are untouched. A malformed value reads as `True` and reports `rebac.E028`, like other audit settings. |
| `REBAC_AUDIT_DENIALS` | `False` | `bool` | Also write a `PermissionAuditEvent` row per denied write (see [Denied writes](#permissionauditevent--append-only-audit)). Off by default: denial traffic (an attacker fuzzing ids) can dominate the table. |
| `REBAC_LINT_BARE_PREFETCH` | `True` | `bool` | Toggle for `rebac.W003` — the structural warning that an RBAC-bound model has an FK / O2O / M2M to another RBAC-bound model. A bare-string `select_related` can load unguarded joined rows; a bare-string `prefetch_related` follows the related manager's source pin, or ambient/non-strict scope when no pin exists. Enabled by default so the risky shape is visible; use `rebac_select_related()` / `rebac_prefetch_related()` or the Strawberry-Django optimizer for protected paths. |
| `REBAC_EVALUATOR_CACHE_SIZE` | `10000` | `int` | Max entries in the per-scope evaluator's check cache, and the bound on its field-visibility memo (least recently used dropped first). |
| `REBAC_KEPT_STATEMENT_BYTES` | `33554432` (32 MiB) | positive `int` | Per-process byte budget for [kept statements](#kept-statements-and-the-policy-fence). The next insertion applies a changed budget. |
| `REBAC_EVALUATOR_SCOPE_REUSE` | `False` | `bool` | Opt in to evaluator decision reuse for live-backed types and transactions within one scope. Owned backing writes, unowned backing saves/deletes and library relationship writes invalidate; unowned bulk updates can remain stale until scope exit. See [Switchable read mechanisms](#switchable-read-mechanisms). |
| `REBAC_ENABLED` | `True` | `bool` | `False` enforces nothing: every caller, with an actor or without, reads and writes every row, and the library issues no permission statement. For a deployment with one trusted user, and for measuring an application's queries without the library's. System check `rebac.W011`. See [Unenforced deployments](#unenforced-deployments). |
| `REBAC_ACTOR_PROFILES` | `True` | `bool` | Inside an evaluator scope, compile statements for the stored grants the actor can hold: one extra statement per scope, actor and database reads which stored relations name the actor, and arms outside that set are not compiled. See [Actor grant profiles](#actor-grant-profiles). |
| `REBAC_CONSTANT_ARM_REACH` | `False` | `bool` | Experimental. Decide fixed-target Boolean questions during scope preparation; a pinned no folds a granting constant arrow, retaining PostgreSQL's planner bound. Stale answers may narrow a read, never widen it. A qualifying yes selects its live union arm. See [Constant arms in reach](#constant-arms-in-reach). |
| `REBAC_EVEN_EXCLUSION_FACTS` | `False` | `bool` | Experimental. Apply existing profile and reach facts at lower-bound occurrences under even policy exclusions, outside convergence calculations. See [Actor facts under even exclusions](#actor-facts-under-even-exclusions). |
| `REBAC_CHECK_ROW_SCOPE` | `False` | `bool` | Experimental. An eligible concrete single check tries its model-row scope after the own witness, when inherited choices or known reach answers exist; a miss follows the ordinary point path. See [A check asks the row scope first](#a-check-asks-the-row-scope-first). |
| `REBAC_STRUCTURAL_PREFETCH` | `False` | `bool` | Experimental. Children of parents a prefetch just admitted are read by foreign key, without their permission statement, where the policy proves the parent's action grants theirs. See [Switchable read mechanisms](#switchable-read-mechanisms). |
| `REBAC_ROW_SCOPE` | `False` | `bool \| "named" \| "always" \| "keys"` | Experimental. `False` uses the compiled scope. `True` and `"always"` use correlated row conditions. `"named"` limits them to queries binding a primary or foreign key to literal values. The correlated forms need PostgreSQL's JIT off. `"keys"` records eligibility for [proposal 0030](./proposals/0030-row-scope-through-keys.md) and runs the same compiled statements as `False`. |
| `REBAC_BOUNDED_WALK` | `False` | `bool \| "prove" \| "decide"` | Experimental. `held` and `held_many` are answered by lookups on the rows the ids name. `"prove"` (or `True`) settles the ids a grant, a column or a parent shows held; `"decide"` reads the whole permission and answers no as well. |
| `REBAC_DISPLAY_FIELDS` | `False` | `bool \| "fallback"` | Experimental. A related row `rebac_select_related` loaded, or a caller-supplied to-one `Prefetch` level (including `rebac_prefetch_related()`) selects, is delivered with the display fields its model declares (`Meta.rebac_display_fields`). `"fallback"`: where the actor may not read the row, instead of raising or leaving it out. `True`: always, without the check. Such a to-one `Prefetch` level may filter only on the key, the matching key and display fields, and only through subqueries, at any depth, scoped to its actor ([native related reads](#field-level-read-gates-read__field)). |
| `REBAC_TRUSTED_IDS` | `False` | `bool` | Experimental. A stored integer identity is converted by cast alone. Library writes always refuse non-canonical model-backed resource and subject IDs (wildcard subjects are exempt). Out-of-band non-canonical IDs have mechanism-dependent outcomes: paths that cast stored IDs may coerce numeric spellings such as `01` to row 1, while paths that compare wire IDs exactly still deny them. Non-numeric casts can coerce on SQLite or raise on PostgreSQL. No consistent answer is promised with trusted IDs for malformed storage; with the default setting these IDs match no row. Scan existing tuples with `rebac unset-ids --noncanonical --check` before enabling it. |
| `REBAC_ZOOKIE_TRANSPORT` | `"none"` | `"none"` \| `"header"` \| `"session"` | Optional cross-request transport for the current Zookie. |
| `REBAC_ZOOKIE_HEADER_NAME` | `"X-Rebac-Zookie"` | `str` | Header name used when `REBAC_ZOOKIE_TRANSPORT = "header"`. |
| `REBAC_ZOOKIE_SESSION_KEY` | `"_rebac_zookie"` | `str` | Session key used when `REBAC_ZOOKIE_TRANSPORT = "session"`. |
| `REBAC_FIELD_READ_MODE` | `"allow"` | `"allow"` \| `"redact"` \| `"omit"` \| `"raise"` | Deny behavior for schema permissions named `read__<field>`. `"raise"` currently degrades to `"redact"` and emits `rebac.W008` until descriptor-level protected fields land. |
| `REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL` | `True` | `bool` | Bulk field redaction has no per-row caveat context; `True` treats conditional `read__<field>` results as denied. Set `False` only when conditional visibility is acceptable without context. |

Each setting is read by the type in the table, in one place (`app_settings`,
`rebac.conf`); no module reads a `REBAC_` setting around it, and a test holds
that. A value the setting does not accept never widens what the library allows.
A string is a string: `"False"` is not `False`, and the library parses no
spelling of a boolean or a number, since Django's settings are Python values
and conversion belongs in the settings module. A boolean accepts `True` and
`False` only (`REBAC_ROW_SCOPE`, `REBAC_BOUNDED_WALK` and `REBAC_DISPLAY_FIELDS`
their documented strings as well), and an int an `int` that is not a `bool`. A
value it does not accept is read in one of three ways:

- **Closed** (a boolean): the reading that widens nothing. On for a protection,
  auditing or the lint (`REBAC_ENABLED`, `REBAC_STRICT_MODE`,
  `REBAC_REQUIRE_SUDO_REASON`, `REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL`,
  `REBAC_AUDIT_ENABLED`, `REBAC_AUDIT_DENIALS`, `REBAC_AUDIT_BYPASSES`, `REBAC_LINT_BARE_PREFETCH`); off for a loosening or a
  mechanism that skips or shortens a permission statement (`REBAC_ALLOW_SUDO`,
  `REBAC_SUPERUSER_BYPASS`, `REBAC_TRUSTED_IDS`, `REBAC_STRUCTURAL_PREFETCH`,
  `REBAC_ACTOR_PROFILES`, `REBAC_CONSTANT_ARM_REACH`, `REBAC_EVEN_EXCLUSION_FACTS`, `REBAC_CHECK_ROW_SCOPE`, `REBAC_ROW_SCOPE`, `REBAC_BOUNDED_WALK`,
  `REBAC_DISPLAY_FIELDS`). `rebac.E028`.
- **Raises** `ImproperlyConfigured` where it is read: a number, a name, a
  dotted path, a subject type or a directory has no safe reading (a default
  could resolve actors another way or name other subjects), `rebac.E028`; the
  storage layout, read at every query, since after a cutover the other table is
  a stale copy, `rebac.E006` (a `str` enum member whose value is one of the two
  is accepted; padding, a plain `Enum` member and a lazy string are not); the
  tracked models, read where the write receivers are connected, which is while
  Django imports the models or in `AppConfig.ready()`, so `django.setup()` fails
  naming the setting and no process starts with a backing model's gate off. No
  check runs then, and none reports it; the error names the item that is not a
  `str` and its type.
- **Refused by its readers**, which receive it as written: `backend()` raises
  `ValueError` for any `REBAC_BACKEND` but `"local"` (`rebac.E001`), every
  field read gate raises `ValueError` for an unknown `REBAC_FIELD_READ_MODE`
  (`rebac.E008`), and an unknown `REBAC_ZOOKIE_TRANSPORT` carries no Zookie,
  which affects freshness across requests and no permission (`rebac.E007`).

The table is every setting the library recognizes. A `REBAC_*` name in
the project's settings that is not in the table has no effect: a misspelled setting is not read, and
the setting it was meant for keeps its default. `rebac.W017` names each such
name, with the setting it is closest to where one is close. It reports a
setting of the project's own under the prefix too; give that another prefix, or
silence the check. `REBAC_RELATIONSHIP_MODEL`, `REBAC_DEFAULT_CONSISTENCY`,
`REBAC_CACHE_ALIAS`, `REBAC_LOOKUP_CACHE_TTL` and `REBAC_GC_INTERVAL_SECONDS`
were in the table up to 0.39.0 and were never read; `rebac.W017` says so for one
that is still set.

A server runs no system checks, so `AppConfig.ready()` logs each setting it
does not accept once per process on the `rebac` logger, with what it is read
as: an error for one that raises, a warning otherwise.

Validation runs in Django's system-checks framework. `rebac.E001` accepts only
the local backend; schema-dependent checks skip backend resolution then, so an
invalid setting is reported as a check rather than crashing `manage.py check`.
A check that reads a setting whose value raises cannot run. It reports that it
did not run, naming the setting, once under each id it checks, at that id's
level and under its own tags, so a run that selects it (`check --database
default --tag database` included) does not pass, and silencing `rebac.E028` does
not hide it.
`rebac.W001` recognizes the shipped auth backend and its subclasses by class
identity, including the two public import paths.

---

## AppConfig and system checks

`apps.py`:

```python
class RebacConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name              = "rebac"
    verbose_name      = "REBAC"
    default           = True

    def ready(self):
        from . import signals
        from . import checks     # noqa: F401  — registers system checks
        signals.connect_tracked_signals()  # app registry only
```

`ready()` also logs each setting whose value it does not accept ([Settings catalog](#settings-catalog)). Connecting the receivers raises `ImproperlyConfigured` for a `REBAC_TRACKED_MODELS` that is not a list or tuple of `str` labels: the receivers are the write gate of a third-party backing model, and a process that cannot read which models they cover must not start. The receivers are connected as each model class is prepared, so the error is raised while Django imports the models, before `ready()` and before any system check; the ready-time log does not run for this setting. Every other setting is validated by the system checks.

**No queries. No model instantiation. No backend resolution at import time.** The backend singleton is constructed lazily on first access via `rebac.backend()` — this avoids `AppRegistryNotReady` and keeps `migrate` fast. Importing `rebac.backends` before app population must not import Django auth models merely for type annotations.

Schema-dependent checks defer an unreadable persisted schema while Django's
migration graph reports pending REBAC migrations. This lets `migrate` upgrade
old backing payloads before the current runtime validates them. Once those
migrations are applied, malformed schema data remains an error; permission
evaluation never adopts this startup tolerance.

System checks (in `rebac/checks.py`):

| ID | Severity | What it validates |
|---|---|---|
| `rebac.E001` | Error | `REBAC_BACKEND` is not `"local"`, the one backend this release ships. |
| `rebac.E002` | Retired | Not reused. |
| `rebac.E003` | Error | `rebac.middleware.ActorMiddleware` is in `MIDDLEWARE` and the authentication middleware it reads the user from (`REBAC_AUTHENTICATION_MIDDLEWARE`) is not. |
| `rebac.E004` | Error | `rebac.middleware.ActorMiddleware` is listed before that authentication middleware, so it would run before the user is known. |
| `rebac.E005` | Error | `REBAC_UNIVERSAL_ADMIN_ROLE` is not a role reference of the form `<namespace>/role:<name>`. |
| `rebac.E006` | Error | `REBAC_LOCAL_BACKEND_STORAGE` is exactly `"denormalized"` or `"registry"`; any other value raises at every query. |
| `rebac.E007` | Error | `REBAC_ZOOKIE_TRANSPORT` is `"none"`, `"header"`, or `"session"`. |
| `rebac.E008` | Error | `REBAC_FIELD_READ_MODE` is not one of `"allow"`, `"redact"`, `"omit"`, or `"raise"`. |
| `rebac.E009` | Error | A field-, attribute-, const- or lineage-backed relation cannot be resolved: missing Django model, identity field, relation path, attribute or filter lookup; a path that ends on a different model than a declared subject type; a generic marker on anything other than a GenericForeignKey on the declaring model, incompatible per-type primary keys, or two generic subject types naming the same canonical model; a filter or attribute that names a database-generated column (`GeneratedField`); a const-backed relation whose target type has no schema definition; or a lineage relation whose path, parent or scope column does not fit ([Lineage-backed relations](#lineage-backed-relations)) or which an arrow follows to a recursive permission. A read whose permission reaches such a relation raises `SchemaError` citing this ID; permissions that do not reach it are still decided. |
| `rebac.W020` | Warning | A lineage parent or scope FK uses a value-writing or DO_NOTHING delete handler; owned ORM updates refuse inconsistent survivors, but database-side scope changes are not validated. CASCADE and DB_CASCADE do not warn. |
| `rebac.W021` | Warning | An explicit lineage segment lacks effective scope/path uniqueness on an alias allowed by the migration router (UniqueConstraint or unique_together); nullable scopes need database-supported NULL-equal semantics. |
| `rebac.E010` | Error | Const-backed arrows form a schema evaluation cycle. The const-arrow validation also bounds the proposed-object preflight; the compiler's support for positive data cycles does not relax this schema restriction. |
| `rebac.E011` | Error | `Meta.rebac_subject_relation` names a relation the model's effective schema definition does not declare. |
| `rebac.E014` | Error (database) | The identity of a resource model, a field-backed target or a dynamic attribute container column cannot be compared with stored tuples: it has no canonical wire/column codec (supported: integer/auto, char/text/slug, UUID). Custom encoded field conversions that SQL cannot reproduce are refused. Fixed Boolean attribute anchors do not require a Boolean codec. |
| `rebac.E015` | Error (database) | A scoped or backing model's **write** alias differs from the relationship write alias. Models a permission reads must share the relationship database alias, because one statement joins them. Separate read replicas are allowed. |
| `rebac.E016` | Error (database) | A recursive component of the policy is refused by the compiler: a permission of the component is reached through the right-hand side of `-` inside the component, or one expression uses permissions of the component more than once. See [Recursion](#recursion). |
| `rebac.E018` | Error | A model on a permission backing path is neither `RebacMixin`, `RebacTrackedMixin`, nor explicitly tracked, so writes to it would not be gated (database check). Auto-created throughs with an owned/tracked endpoint and configured User/Group models are tracked automatically. Invalid `REBAC_TRACKED_MODELS` labels are errors too. A value that is not a list or tuple of `str` labels stops `django.setup()` before any check runs, so this check reports it only where the setting changes in a running process. |
| `rebac.E021` | Error | The schema declares a caveat but `cel-python` (the `caveats` extra) is not installed, so caveat bodies cannot be validated or evaluated. |
| `rebac.E023` | Error | A `RebacMixin` / `RebacTrackedMixin` model's declared base manager returns a queryset that is not a `TrackedQuerySet`, or one that filters rows. The library reads a model's rows and owns its gated writes through the base manager. (`E020` and `E022` are reserved by proposals 0011 and 0013.) |
| `rebac.E024` | Error | A `RebacMixin` model's default manager returns a queryset that is not a `RebacQuerySet`. Django's admin, model forms, related managers and `validate_unique()` read rows through `_default_manager`; a plain manager there leaves those reads unscoped with no `MissingActorError`. Override `objects` only with a `RebacManager` subclass. |
| `rebac.E025` | Error | MySQL wire identity or caveat name columns lack NO PAD binary collations, or could not be checked. Defers the affected checks while 0014 or 0015 is pending on a migratable alias. Otherwise gives exact repair statements. Verify with `check --database <alias>`; see [Identity collations](#writes). |
| `rebac.E028` | Error | A setting's value is not one the setting accepts ([Settings catalog](#settings-catalog)): the message names the setting, the value's type and what it is read as, and the hint what to write. A boolean is read closed meanwhile, and any other setting raises `ImproperlyConfigured` where it is read. The storage layout and the tracked models are reported by `E006` and `E018`, the backend, the field read mode and the Zookie transport by `E001`, `E008` and `E007`. (`E026` and `E027` are reserved.) |
| `rebac.E029` | Error | Invalid installed sources or a refused stored schema. Stored refusals and built-in relation collisions produce an error with a repair hint; existing built-in collisions remain loadable at runtime in 0.42.4. `rebac sync` and `migrate-storage` defer stored E029 for repair; unrelated errors still block them. |
| `rebac.E030` | Error | With `REBAC_AUDIT_ENABLED = True`, transactional audit owners and `PermissionAuditEvent` have different write aliases, or the audit model cannot migrate on the owner alias. Co-locate these writes. Runs in ordinary `check` and `runserver`, without database tags. |
| `rebac.E031` | Error | On a selected alias, the configured relationship table is empty and the alternate holds rows. Pin the populated layout or copy with `--database <alias>`. The first relationship write also guards this condition. Deferred for pending rebac migrations, unavailable tables/databases, and the storage-copy command. |
| `rebac.E032` | Error | Installed sources or the active schema declare `read__<field>` on a resource-bound model where the name resolves to an existing field without a column: forward or reverse many-to-many, reverse FK or one-to-one, GenericRelation or GenericForeignKey. Such declarations provide no field protection; gate concrete backing keys instead. Unresolved names remain ordinary permissions and produce no diagnostic. Concrete field names, attnames, `pk` and inherited fields remain accepted. |
| `rebac.E033` | Error | An eligible native relation descriptor is missing or was replaced after model preparation: forward FK/ForeignObject, forward or reverse one-to-one with a resource-bound endpoint, or GenericForeignKey (whose target type is dynamic). Keep rebac's prepared descriptor; declare consumer descriptor subclasses before preparation. This check performs no queries. |
| `rebac.E034` | Error (proposed) | Invalid `Meta.rebac_anchor` at this policy generation. Check the model's generic pointer, content-type and id columns, matching nullability, own-parent eligibility, cycles and agreement with each end's canonical model and stored identity domain. See [Anchors](./proposals/0030-row-scope-through-keys.md#anchors). |
| `rebac.W001` | Warning | `rebac.backends.RebacBackend` not in `AUTHENTICATION_BACKENDS`. |
| `rebac.W002` | Retired | Not reused. |
| `rebac.W003` | Warning | An RBAC-bound relation exists where bare `select_related("rel")` / `prefetch_related("rel")` can be unsafe outside the REBAC helpers or Strawberry-Django optimizer. |
| `rebac.W004` | Warning | A role definition (`<namespace>/role`) does not list the members of `REBAC_UNIVERSAL_ADMIN_ROLE` (`<role>#member`) among the subjects of its `member` relation, so a grant of that role does not reach it. Reported only when the setting names a role. |
| `rebac.W005` | Warning | Registry storage is configured; 1.0 removes it. Freeze writes, run `rebac migrate-storage --to denormalized` (`--replace` for a non-empty destination), then change the setting before resuming writes. |
| `rebac.W006` | Warning | `REBAC_ZOOKIE_TRANSPORT = "session"` without `django.contrib.sessions`. |
| `rebac.W008` | Warning | `REBAC_FIELD_READ_MODE = "raise"` currently degrades to `"redact"` until descriptor-based protected fields land. |
| `rebac.W009` | Warning | A text attribute-backed column declares a case-insensitive collation (`*_ci`, or the MySQL default), so SQL scoping and Python checks could disagree on container ids. Best-effort detection. |
| `rebac.W010` | Warning | An active stored override has a missing target row or local expression reference and is ignored until repaired. Missing arrow targets use empty-arm semantics, not W010. Sync reports newly unapplicable rows and a count of existing ones. |
| `rebac.W011` | Warning | `REBAC_ENABLED` is `False`: no permission is checked, and every caller reads and writes every row. |
| `rebac.W015` | Retired | Not reused. |
| `rebac.W016` | Warning | The stored policy is behind the installed apps: it holds backed relations an earlier `rebac sync` wrote, which the apps no longer declare as stored and which do not fit the current models (a type renamed or retired, a backing column moved), or it lacks a `Meta.rebac_subject_relation` the apps declare. `rebac.E009` and `rebac.E011` are not raised for these; what the apps declare in their place is checked instead. Until `rebac sync` runs, a read that reaches such a relation raises `SchemaError`. A relation an administrator edited or created, and one stored as the apps declare it, are checked as they are. |
| `rebac.W017` | Warning | The project's settings hold a `REBAC_*` name that is not a setting of the library ([Settings catalog](#settings-catalog)), so nothing reads it: a misspelling, for which the hint names the closest setting where one is close, or a setting an earlier release removed, which the message says. |
| `rebac.W018` | Warning | An identified DRF URL lacks identity on an admitted permission branch. Its actor remains anonymous until an identity hook runs; preserve callback metadata and install `RebacIdentity` or `RebacPermission`. Dynamically hidden targets cannot be reported. |
| `rebac.W019` | Warning | Names each `REBAC_AUDIT_BYPASSES` or `REBAC_AUDIT_DENIALS` switch read as True (including malformed values, which also report E028) that has no effect because `REBAC_AUDIT_ENABLED = False`. |
| `rebac.W022` | Warning | Both relationship tables hold rows on a selected, fully migrated alias; the configured table may be a stale or partial copy. Verify the authoritative layout, replace stale destination rows explicitly and clean the inactive table after cutover. |
| `rebac.W023` | Warning | An identifier in installed sources or stored policy breaks a SpiceDB naming rule. Names accepted in 0.42.3 remain accepted locally; SpiceDB refuses the exported schema. Also reported by `rebac check`, `rebac sync --check` and `rebac build-zed`. Rename schema and stored relationship references explicitly before future refusal. |
| `rebac.W024` | Warning | An arrow target is missing on some or all subject types of its source relation in composed installed sources or stored policy. One warning per relation/target lists affected permissions, deduplicated across both schemas. Applies to every relation kind; missing types contribute nothing as in SpiceDB. Targets may be relations or permissions. Silence one target with `SILENCED_SYSTEM_CHECKS = ["rebac.W024:namespace/type#relation->target"]`; the relation-only form silences every target through that relation. |
| `rebac.W025` | Warning (proposed) | A model declares no anchor while a possible parent declares one, ending the physical walk early. The database check also reports each declared anchor without matching live readiness by model, pointer and alias. Such reads use the unanchored form. |
| `rebac.W101` | Retired | Not reused. |

`rebac.E026`, `rebac.E027` and `rebac.W012` to `rebac.W014` are not assigned in this release.

`rebac.E014`, `rebac.E015`, `rebac.E016` and the backing-path form of
`rebac.E018` read the stored schema, so they run only as database checks:
`manage.py check --database <alias>`, and the checks `migrate` runs.

Users silence individual checks via Django's `SILENCED_SYSTEM_CHECKS = ["rebac.W001"]`.

---

## Authorization backend

Inactive Django users still resolve as actors. `RebacBackend.has_perm` denies
inactive users; direct checks and actor-scoped querysets use their subject
identity. Keeping inactive users out of requests is the authentication layer’s responsibility.

`RebacBackend` does not authenticate; it routes Django permission checks into
REBAC. Inactive users deny. For a concrete object, `has_perm(user, perm, obj)`
maps the codename to an action and checks that object. Without an object,
mapped model permissions use an empty resource ID to ask whether the actor has
any accessible row or a row-independent grant. `has_module_perms` applies the
same model-level semantics for each registered resource's
`Meta.rebac_default_action` (or `read`) and returns true on the first
effective grant, including group, wildcard, and field-backed paths.
Proposed-row create authorization still uses `check_new`, because model-level
admission does not authorize a particular candidate's relationships.
Django's async permission walk calls `ahas_perm` and
`ahas_module_perms` on each backend. `RebacBackend` supplies those methods
through the same sync permission logic, executed in a thread-sensitive
worker so ORM access is safe from async views.

**Codename mapping.** Default mappings (`{view_, change_, delete_, add_}_<model>` → `{read, write, delete, create}`) ship in `rebac.codenames`. Per-package overrides via:

```python
# yourapp/apps.py
class YourAppConfig(AppConfig):
    rebac_codename_map = {
        "yourapp.share_post":   "share",
        "yourapp.archive_post": "archive",
    }
```

### Unenforced deployments

`REBAC_ENABLED = False` switches enforcement off for the whole process ([proposal 0021](./proposals/0021-unenforced-deployments.md)). It is a deployment's statement that it has one trusted user, or a way to measure an application's own queries; it is not a bypass, and nothing about it is per request. `False` stops the deciding only: the library still stores relationships and synchronises the policy.

Enforcement decides what is checked, never who is asking. HTTP and Channels
still install the requester. `current_actor()` reports that identity, and
`effective_actor()` returns the pinned reader (otherwise the ambient actor)
with `is_unscoped=True`. Identity alone must never be used as a scoping decision;
callers must also inspect the bypass flag.

| Surface | With `REBAC_ENABLED = False` |
|---|---|
| Querysets (`with_actor`, ambient actor, no actor) | No scope is added, whatever actor is pinned; a strict call without an actor does not raise. |
| Fetched rows | Still stamped with their reader (`instance.actor()`): the queryset's actor, the carrying row's, or the ambient one. Code that trusts a prefetched row by its stamp keeps doing so. |
| `rebac_select_related`, `rebac_prefetch_related` | Django's own statements: no guard, no scoped prefetch. |
| Field read gates | Nothing is redacted or omitted. |
| Model `save`, `delete`, `check_access`, `check_candidate`; bulk `update`, `delete`, `bulk_create`; many-to-many and backed-edge gates | Allowed, without an actor. |
| `backend().check_access`, `has_access`, `check_bulk_permissions` | Allowed, reason `"permissions are not enforced"`. |
| `held`, `held_many` | Every candidate id. `grants_all` is `True`. |
| `accessible` | Every row of a type that stores rows; for a type whose objects exist only in relationships, the ids relationships name as resources. |
| `queryset_filter`, `permission_expression` | `Q()` and a true value. |
| `check_new`; `@require_permission`; the Django auth backend (`has_perm`, `has_module_perms`); the DRF permission class; the MCP tool gate | Allowed, without an actor. Each of these decides by itself and reads the setting. |
| The GraphQL adapter, the DRF filter backend, the permission expression | Unrestricted: each asks a queryset or the backend above. |
| `write_relationships`, `delete_relationships`, `rebac sync`, `lookup_subjects` | Unchanged. Relationships and the policy are still stored, so the same database decides again when the setting is removed. |

No permission statement is issued on any of these paths, and no bypass audit row is written: there is no bypass to give a reason for. The library says so instead: `rebac.W011` in the system checks, and one `WARNING` on the `rebac` logger when the application starts.

**Superuser bypass.** Preserved by default for operational ergonomics. With enforcement on, when `REBAC_SUPERUSER_BYPASS = True` (default) and the user is an *active* superuser, two surfaces short-circuit:

1. `RebacBackend.has_perm(user, perm[, obj])` returns `True` immediately (this section's existing behaviour). Used by Django admin's "can the user see this row / use this app" probes.
2. `ActorMiddleware` opens a `sudo(reason="superuser-bypass")` bracket for the request lifetime only when its resolver returns the active superuser's own subject, so ambient querysets such as `Model.objects.all()` bypass row scoping. An explicit `Model.objects.with_actor(superuser)` remains scoped to that actor, as does `RebacFilterBackend`; an explicit actor takes priority over ambient sudo.

The middleware path routes through the public `sudo()` API, so each elevated request emits a `KIND_SUDO_BYPASS` audit row when `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True` and obeys `REBAC_ALLOW_SUDO` — when sudo is globally disabled, the middleware short-circuit is suppressed too (fail-closed: a tenant that turned sudo off shouldn't get an implicit superuser elevation). Strict tenants disable both surfaces by setting `REBAC_SUPERUSER_BYPASS = False`.

---

## The unified check API

[Borrowed from Odoo 18 PR #179148. Locked.]

`instance.check_candidate(action, *, context=None, consistency=None) -> CheckResult`
asks whether the effective actor could perform `action` on the instance **as
constructed**. It never authorizes a stored row. For example,
`Post(vault=v).check_candidate("read")` asks about that proposed post under
`v`. On the same unsaved instance, `check_access("read")` still asks whether
the actor can read any post. Only `create` gives the same candidate check
through both methods on an unsaved instance.

```python
class LocalBackend:
    def check_access(
        self, *,
        subject: SubjectRef,
        action:  str,
        resource: ObjectRef,
        context: dict | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> CheckResult:
        """Three-state: HAS / NO / CONDITIONAL.
           Combines model-level and record-level checks.
           An empty resource ID asks whether any row is accessible, also
           considering row-independent grants. Proposed-row create
           authorization uses check_new() with candidate relationships."""

    def has_access(self, *, subject, action, resource, context=None) -> bool:
        """Boolean shorthand. CONDITIONAL collapses to False."""

    def check_bulk_permissions(
        self,
        items: Iterable[CheckItem],     # CheckItem(subject, action, resource, context=None)
        *,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> list[CheckResult]:
        """One three-state result per item, in the order given: what
           check_access() answers for that item. Mirrors SpiceDB's
           CheckBulkPermissions. An error that check_access() would raise
           for an item is raised by the call. LocalBackend shares work between items."""

    def accessible(
        self, *,
        subject:        SubjectRef,
        action:         str,
        resource_type:  str,
        context:        dict | None = None,
        consistency:    Consistency | None = None,
        at_zookie:      Zookie | None = None,
    ) -> Iterable[str]:
        """Enumerate resource_ids the subject has `action` on."""

    def held(
        self, *, subject, action, resource_type, ids,
        context=None, using=None,
    ) -> set[str]:
        """Which candidate ids hold the action; depth-uncertain ids do not hold."""

    def held_many(
        self, *, subject, actions, resource_type, ids,
        context=None, using=None,
    ) -> dict[str, set[str]]:
        """Held candidate ids for each action; equal unmodified permissions decide once."""

    def lookup_subjects(
        self, *,
        resource:     ObjectRef,
        action:       str,
        subject_type: str,
        context:      dict | None = None,
        consistency:  Consistency | None = None,
        at_zookie:    Zookie | None = None,
    ) -> Iterable[SubjectRef | WildcardSubject]:
        """Reverse: who has `action` on this resource?
           Powers share-with-user search and audit views."""

    def write_relationships(self, writes: Iterable[RelationshipTuple]) -> Zookie:
        """Atomically commit relationship rows. Returns a consistency token."""

    def delete_relationships(self, filter_: RelationshipFilter) -> Zookie:
        """Atomically delete matching relationship rows.

        Every field on ``RelationshipFilter`` uses wildcard-on-empty
        semantics — an empty value means "don't filter on this column"."""

    def delete_relationship(self, tuple_: RelationshipTuple) -> Zookie:
        """Atomically delete one relationship identity, ignoring caveat metadata.

        Diverges from authzed.api.v1 by intent: SpiceDB expresses
        tuple-shaped deletes via ``WriteRelationships`` with
        ``OPERATION_DELETE``. Adding a dedicated verb keeps the local
        ergonomics — empty ``optional_subject_relation``
        as exact values rather than wildcards — without forcing every
        caller to construct an updates-with-operation list."""

    def schema(self) -> Schema:
        """Return the installed schema AST.

        Mirrors SpiceDB's ``ReadSchema``. Required by engine-side
        semantic checks (notably ``rebac.check_new``) that walk
        permission expressions before any row exists. LocalBackend serves
        the in-memory composed schema;
        a future remote adapter may parse ``Client.ReadSchema()``."""
```

`LocalBackend.accessible()` enumerates authorized IDs for a resource type.
`LocalBackend.held()` checks a bounded candidate set through the compiled read
path. A depth-uncertain candidate counts as not held rather than raising as
`check_access()` does; other candidates retain their answers. Queryset scoping
uses `queryset_filter()` and its compiled predicate.

`CheckResult` carries the three-state result, missing caveat parameters and an
optional `reason`. Unknown resource types and actions, and denials for unknown
subject types, preserve their diagnostic reason. Callers may retry conditional results with additional context.
The built-in anonymous actor is not an unknown type. An undeclared subject type
on a cyclic row receives the diagnostic denial instead of a depth error.
For caveats, a declared parameter with a `None` value is missing even when
its key exists. Missing parameters are explicitly bound as unknown, even when
their names also denote CEL types or functions (`type`, `int`, `size`, etc.).
CEL reserved words and parameters that cel-python cannot bind, such as the
package prefix `google`, are refused at schema load with an error naming the
parameter. `any`, map and list parameters, including nested values, are
converted from JSON to CEL values. Declared collection element types are
checked recursively. Booleans and strings require their JSON types; numbers
accept numeric values and decimal strings, with integral values required for
`int` and `uint`. Bytes require base64 strings, timestamps require RFC 3339
strings, and durations require Go duration strings (hours through nanoseconds).
Invalid values raise `CaveatUnsupportedError`, even in an unused branch.
Creating a CEL environment preserves the application's recursion limit.
With all inputs supplied, a CEL lookup or function failure raises
`CaveatUnsupportedError` unless a decided Boolean branch discards it; it is not
a missing parameter. Full and partial
contexts use the same evaluator: a decided `&&`/`||` branch discards errors in
the other branch, including errors inside macros.
Schema validation compiles CEL with cel-python and walks its syntax tree to
reject free identifier roots absent from the caveat's declared parameter list,
leading-dot identifiers, non-bare macro binders, and unsupported `reduce`.
Only declared parameters enter the CEL activation. Schemas without caveats do
not require cel-python; a caveat schema without it reports `rebac.E021` at check time.
Macro-bound variables, literals, and CEL built-ins are not free identifiers.
Runtime and coercion errors name the caveat and parameter names, never caller
context values, including through chained exception causes and contexts.

### `check_new` — preflight against not-yet-persisted resources

Auto-CRUD create paths need to authorise a row *before* it exists. The
permission expression on the resource type may reference relations that
the new row would carry once written — e.g.::

    definition blog/post {
        relation vault: blog/vault
        permission create = vault->write
    }

There are no ``Relationship`` rows on ``blog/post:<id>`` yet, so
``LocalBackend.check_access`` short-circuits to deny. Instead the caller
supplies the relations the new row *would* point at, and
:func:`rebac.check_new` evaluates the expression against that virtual
overlay::

    from rebac import check_new, SubjectRef

    result = check_new(
        subject=SubjectRef.of("auth/user", "alice"),
        action="create",
        resource_type="blog/post",
        relationships={"vault": [SubjectRef.of("blog/vault", "v1")]},
    )
    if not result.allowed:
        raise PermissionDenied(result.reason)

Arrow hops walk into the (real) target via the active backend's
``check_access`` (answered by the compiled predicate), so all post-hop evaluation reuses the canonical
semantics. The right operand of an intersection and the whole excluded
expression carry constraint mode across virtual relations, subject sets and
arrows: their wildcards cover qualified actors of the same type. A granting
wildcard still excludes qualified actors. Caveat-conditional outcomes propagate as
``CONDITIONAL_PERMISSION`` with the union of missing caveat
parameters. The dispatch (operator precedence, sub-permission cycle
detection, ``anonymous`` / ``authenticated`` built-ins, tri-state
combinators, ``REBAC_DEPTH_LIMIT``) uses ``rebac.schema.walker``. Persisted
checks, including caveated checks, use the compiler. The public preflight
observations in `spec/test_preflight_semantics.py` compare with SpiceDB.

Unfiltered const-backed relations are injected into the virtual overlay from the
schema. If a new `blog/post` declares `relation admin: platform/role //
rebac:const=admin`, `check_new()` behaves as if the proposed object carried
`#admin @ platform/role:admin`, then evaluates `admin->member` through the real
backend store. Non-empty or unknown caller entries for these bare-ID constants
raise `SchemaError`.

Caller-supplied overlay subjects with empty IDs or invalid subject shapes refuse
the whole preflight, as do unknown overlay relation names. The empty virtual resource
ID used internally by the walker is not an overlay subject.

`check_new` retains its existing virtual-relationship-only signature. Django
create paths construct the candidate first, including Python defaults, then
`proposed_forward_relationships` projects the field-backed and filtered-constant
relations that `create` depends on, including dependencies through named
permissions and arrow sources. A resolved constant owns `matches_candidate`;
its predicates use typed SQL literals, including declared column collations, on
the write alias without reading a persisted source row. Unreferenced backings
are not resolved, queried, filtered or marked unknown.

`RebacMixin.check_candidate` uses the same projection and `check_new` for
the requested action. A model without a resource type returns
`CheckResult.has(reason="no resource type")`. Otherwise
`effective_actor(strict=True)` resolves the reader as for `check_access`.
Missing authority in strict mode raises `MissingActorError`. An unscoped
check returns `CheckResult.has(reason="unscoped")`. For a scoped check the
backend validates `consistency` as for an unsaved `create`. The projection,
hook and checks of stored targets use the instance's write alias, with the
supplied caveat `context` passed to `check_new`.

Even if the instance has a primary key or was loaded from the database,
the check never looks up the row at that key to supply its fields or tuples.
A required deferred column raises Django's `FieldFetchBlocked` instead of
refreshing the row. Relations can still lead to real targets. For `write`
on a multi-table child, each inherited resource table also has to allow
`write` on a candidate built from the child's proposed values for its
columns. A denial decides the result. Otherwise any conditional answers
combine their missing caveat parameters. Other actions check only the
instance's own type. To ask what a save would do, use `check_save()`, which
also checks stored rows, changed fields and affected edges.

Direct `check_new` callers supply filtered-constant facts through the existing
`relationships` overlay, just as they supply field-backed facts. They must
project the matching fixed target, an empty tuple, or `None` truthfully;
`check_new` evaluates those supplied facts without reading a candidate. Omitted
filtered-constant facts are unknown. Model hooks still cannot supply any
library-owned backing, and bare-ID constants cannot be overridden.

`create()`, `insert(obj)`, a new instance's `save()`, and every row of
`bulk_create()` use `check_new` as the single evaluator. A backing whose first
hop is reverse FK, reverse O2O, or many-to-many is genuinely empty on the new
row and contributes `()`. A single-hop, unfiltered forward FK/O2O that stores
the target's REBAC identity projects its prepared scalar without a query,
including fields inherited from concrete MTI parents. Non-direct identities,
forward multi-hop paths, and filtered backings resolve their targets on the
write alias; filters on resolved targets and known candidate scalar values
are evaluated by Django on that alias.

Models contribute post-save tuple facts through
`RebacMixin.proposed_relationships(self, *, using: str | None = None) -> Mapping[str, Iterable[SubjectRef | Model]]`,
which defaults to `{}`. A hook that resolves subjects must use the supplied
write database alias `using`. Field-backed relations remain library projections;
the hook declares other relations the row will carry once persisted, while
other post-insert facts remain unknown to the candidate gate. Omitted tuple
relations retain `check_new`'s empty/no-row semantics. `_check_new_model`
merges these contributions for `check_candidate(action)`, `save()`, `create()`,
`insert(obj)`, each `bulk_create()` candidate, and `check_access("create")` on
an unsaved instance. Unknown relation names and field-backed or const-backed
entries raise `SchemaError`, even when unreferenced or empty. Valid unreferenced
relations are ignored without iterating or resolving their subjects; referenced
model instances use `to_subject_ref` and accept any subject form the schema
accepts for that relation, subject to the [wildcard rule](./ZED.md#public-read-access).
For example, a model that writes a `contributor` tuple for the creating actor
after save can propose `{"contributor": [actor]}` for
`relation contributor: auth/user`. The hook is trusted self-assertion: a fact
the row does not actually carry after the write can silently grant access;
omitting a fact it does carry can deny access. The gate does not verify these
promises after writing. The application must persist the promised tuples in
the same transaction. `bulk_create()` never calls `save()`, so bulk paths must
write the promised tuples themselves.

Unknown is distinct from empty: missing filtered-constant candidate facts,
database-default/expression values, unset
insert-assigned MTI parent links, and paths or filters whose facts cannot be
established before insertion contribute `None` in
`check_new(relationships=...)`. A forward path with a later reverse
or many-to-many hop is also unknown, since that set can change on insertion.
An unknown relation denies an arm referencing it directly, through an arrow,
or through a named permission, including under intersection or exclusion.
The shared walker preserves this structural unknown through `&` and `-`;
only an independently allowed union arm can authorize without it. Unreferenced
unknown relations have no effect. This structural uncertainty is a denial,
not a caveat whose missing context the caller can supply.

For referenced backings, unresolvable configuration, non-scalar prepared FK
identities, missing targets where a fetch is performed, and missing target
REBAC identities still raise before any insert. The direct-identity fast path
does not query target existence; database FK constraints remain authoritative.
An actor-scoped adding `RebacMixin` resource instance is always saved as an
insert, even when its primary key is already populated; `force_update` and
`update_fields` are invalid for all adding resource instances. Models without
a REBAC resource type retain Django's ordinary save behavior without resolving
an actor or rewriting `force_insert`. Load an existing resource row before updating it.
`bulk_create()` accepts only instances whose exact model class matches its
queryset model.
For actor-scoped multi-table inheritance, every table in the inheritance chain
is insert-only: a child `create` grant cannot authorize updates to an existing
parent row. Attaching a child table to an existing parent requires an explicit
trusted bypass or an application command that separately checks the parent write.

`insert(obj)` is the persistence seam for prepared instances from forms or
GraphQL mutation resolvers; `create(**kwargs)` constructs an instance and calls
it. It accepts only unsaved instances of the queryset's exact model, rejects a
conflicting database alias, and saves on the queryset's write alias with its actor
pinned and its explicit sudo reason cleared after the save. Queryset scope owns
the write: an actor or sudo pinned on the instance itself is replaced, so a
prepared instance carrying its own scope saves through `instance.save()` or
`Model.objects.with_actor(actor).insert(obj)`. Domain factories that must run
for both paths override `insert` on their queryset, not `create` on the
manager; `RebacManager.from_queryset` exposes the override automatically.

**Deliberately outside ``LocalBackend``.** ``check_new`` is a free
function, since SpiceDB ships no "check with proposed tuples" RPC. It
evaluates the unsaved row's proposed relationships in memory and sends
arrow hops to `LocalBackend.check_access`.

Limitations (0.4):

* Caveats on the **top-level virtual tuples** are not supported — known
  relations in the ``relationships`` overlay are bare ``SubjectRef`` sequences
  with no caveat name or pinned context. A virtual tuple is therefore uncaveated:
  it must match an explicitly uncaveated allowed-subject alternative or is
  treated as absent, including on virtual arrow hops. Request context cannot
  make an unsupported virtual caveated tuple valid. Caveat-conditional ``create`` permissions still
  resolve correctly for the *post-hop* targets (the real rows
  ``check_access`` walks into).
* Subject-set candidates (``auth/group:eng#member``) inside a virtual
  relation list are resolved through the backend on the real group row
  — that subject-set walk costs one dispatch level.
* A caller-supplied virtual subject of a model-backed type must use that
  model's canonical identity spelling, including subjects supplied by MCP
  create relations and subject-set candidates. A non-canonical candidate
  refuses the whole preflight; it is never silently dropped from an exclusion.
  Schema-owned const targets retain their declared wire spelling. Schema-declared
  `type:*` wildcards remain subject classes rather than concrete model IDs.

---

### Django model validation and stored identity references

`RebacMixin.full_clean()`, `validate_unique()` and `validate_constraints()`
retain Django's validation rules and add one access decision. A rule that
compares this row with other rows (a unique field, `unique_together`,
`unique_for_*`, a `UniqueConstraint` or any constraint other than a
`CheckConstraint`, a primary key only for a row being added with its key
set, none whose values are all `None`, none naming an excluded field, as
Django itself checks) reads rows the actor may not see. Under an actor it
runs with every row visible only after `check_save()` admits this candidate,
in a system context whose audit row names that actor. `check_save()`
rehearses the save: the model's own `save()` runs inside a transaction that
is rolled back, so a consumer override's effects outside the database happen
during validation as they would during the save. When the gates refuse, or
the rehearsal cannot reach them (a related row that does not exist, a
`ValidationError` the consumer's `save()` raises, a `TypeError` or
`ValueError`), the step still runs, as the actor alone: the rows the actor
can read answer, no ambient bypass applies, and the cross-row rules leave
out the gated fields a filter would be refused on, by the filter guard's own
rule per model class (none in `"allow"` mode; otherwise the `read__<field>`
gates that do not hold on every row). A `CheckConstraint` reads the instance
alone and is never left out for that reason. A refused save therefore learns
nothing it could not read, and Django's own errors (a duplicate it can see, a
`CheckConstraint`) still stand as form errors. Inside a rehearsal nothing is
elevated: the instance being checked skips its cross-row rules (the enclosing
call runs them), and any other row a consumer `save()` cleans there validates
as the actor alone, since a bypass entered inside the rolled-back transaction
could not be audited. A loaded row also excludes
the fields redacted when it loaded, which its save leaves unwritten. The
decision is taken once per outermost call, whether that is `full_clean()` or
a direct `validate_unique()` / `validate_constraints()` as a `ModelForm`
makes them; while `check_save()` runs, and inside the rehearsal it drives,
the decision is pending, so a consumer `save()` that cleans again never
validates with more access than the actor, whichever call is outermost. The
instance marker that carries the decision is removed on every outermost
exit and is not pickled. The instance's pinned actor outranks an ambient
bypass, as everywhere: an instance bypass (`sudo`) or a queryset's unscoped
insertion authority makes every row visible during the validation step,
sharing the bypass's reason with the save and, with `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`,
its audit entry. With no actor
and no bypass the rules run as they are, and strict mode refuses the
actor-less read. Models without
resource policy and steps without a cross-row rule run unchanged, with no
rehearsal. A `ModelForm` makes the two direct calls separately, so it pays
two rehearsals per `is_valid()` (and two bypass rows when auditing is enabled); one decision per form is
a later optimisation. Known limitation: Django's `clean_fields()` validates
a foreign key through `_base_manager`, so a hidden row's id passes where a
nonexistent id does not; that existence oracle predates this section and is
not closed by it.

`rebac.proposed_forward_relationships(instance, definition, *,
required_relations, using=None)` is the canonical candidate projection already
used by native create checks. It returns required field-backed and filtered
constant relation facts, preserving unknown (`None`) versus known empty
(`()`) facts and the write alias. It does not add model-proposed tuple facts or
replace `check_new`. Callers asking about a retained snapshot own whether its
missing reverse/tuple relations can be known; the projection does not infer
historical facts from current rows.

`rebac.user_subject_type()` reads the installed auth model's declared resource
identity, falling back to `REBAC_USER_TYPE` with the native `REBAC_TYPE_PREFIX`.
The user branch of `to_subject_ref()` shares this owner. It needs no fabricated
user instance, database lookup or downstream namespace parser.

`rebac.model_identities(model, instance)` returns the resource and subject
identities owned by that Django model view. Model lifecycle receivers use the
same resolver; callers composing a multi-table retirement may ask each existing
model view separately. It does not discover a deletion graph or decide whether
a referenced row may be retired.

Both native relationship storage querysets expose `.referencing(identities)`:
a filtered queryset of stored tuples naming any supplied `ObjectRef` as either
resource or subject. Empty input selects no rows. Chained filters and explicit
database aliases are retained, and the registry shape translates the same wire
columns as its other public filters. Native cleanup and callers share this
predicate; cleanup's existing transactional invalidation, router safeguard,
batching and registry-resource cascade remain unchanged. This is an ORM storage
query contract, not an additional backend permission RPC.

### Schema source and projection APIs

The schema library owns source resolution, canonical rendering and additive AST
editing. `rebac.schema.resolve_schema_path(app_config)` resolves a declared
relative/absolute source (None means `permissions.zed`), returns None for absent
files and raises for non-files. `render_zed(schema)` preserves semantic headers,
directives, caveats, bindings and expressions; `include_backing=False` explicitly
omits local relation backing for SpiceDB export. Ordinary comments and source
whitespace are not AST data. `Definition.extend(...)` returns a new definition,
rejecting name collisions and permission arms without an existing target.

`permission_object_sources(schema, resource_type, permission, object_type=...)`
reports statically named objects in positive expression branches, including
constant bindings, arrows and subject sets. Union/intersection visit both sides;
exclusion omits its right subtree. Cycles terminate; missing targets contribute
nothing; unknown AST nodes fail loudly. Generic and wildcard subjects never
invent IDs. This is syntactic over-approximation for introspection, not an access
check. `roles_reaching` delegates to this same operation.

`RebacQuerySet.scoped()` returns an eagerly scoped clone suitable for SQL
subqueries, pinning the actor resolved at the call. `scoped_for_aggregate()` also
disables instance field redaction and fails closed without an actor in both
strict modes. It preserves caller-authored filters, annotations, database alias,
ordering and SQL cardinality; it adds no joins. Callers must separately validate
field-gated projection axes and the cardinality of their own joins. Explicit
actors continue to override ambient sudo. Cloning or changing actor/action must
never retain a stale scope predicate. Boolean and SQL set combinations retain
the left queryset actor/action policy across all operands; rebinding replaces
the restriction on each operand without mutating the original querysets.
Boolean combinations require REBAC querysets so empty-query fast paths cannot
return a plain unscoped manager. Django's bounded primary-key subqueries for
sliced Boolean operands inherit the combination's actor/action, including on
rebinding; independently authored subqueries retain their own actor. A sliced
base-manager fallback retains the configured REBAC queryset class and Django's
result projection without reusing operand result caches. Native `resource_id_attr` and
`subject_id_attr` are public top-level exports. A registered model uses its one
resource identifier for both object and subject identity; legacy User/Group models
without resource metadata retain the separate user-setting fallback.
Identity attributes must read scalar instance values: `pk` includes Django's
multi-table parent-link primary keys, and relation `attname` attributes expose
their stored values. Relation descriptors returning model objects are rejected.
The relation's underlying target field owns column conversion; a parent-link
primary key needs no consumer-specific identity override.
For key-based row scopes, the bounded walk and finite recursive paths, an
integer primary key includes a chain of primary-key one-to-one parent links
ending at a stock Django integer primary key. Each query uses its own model's
key column. An ordinary one-to-one key, a non-key link or a custom integer
field does not qualify. The compiled scope can still bound a read by a
separate unique integer identity.
Model identity resolution rejects `None` and empty strings before constructing
an object reference, and `to_subject_ref()` rejects them for every kind of
principal. Empty resource IDs are model-level backend-check sentinels,
asking for any accessible row or a row-independent grant; they are not the
identities of saved rows. One rule holds for `None`: every constructor of a
reference reads it as the empty id (`ObjectRef(type, None)`,
`SubjectRef(ObjectRef(type, None))`, `SubjectRef.of(type, None)`), and `held()`
and `held_many()` read a `None` candidate the same way. Every entry answers
`None` as it answers the empty id, and no statement receives `None` as an
object's id. `write_relationships()`, and the helpers that write through it
(`memberships.grant()`, `roles.grant()`, `roles.imply()`), refuse an empty
resource id and an empty subject id, `None` included: a wildcard subject is
`*`, and an empty id names nothing. A `SubjectRef` whose id is empty is the
actor with the empty id; a row that names it can come only from an earlier
version or from a direct write to the relationship models, which store rows as
written. Earlier versions also stored the text `"None"` as the subject id of a
principal whose id attribute was unset; such a row is named only by that text.
`manage.py rebac unset-ids` lists both kinds, and the principals whose id
attribute is unset ([Management commands](#management-commands)). Proposed-row create
checks use `check_new()` with the candidate's relationship overlay, and so does
`instance.check_access("create")` on an unsaved instance: it asks about that
candidate, not about any row. For every other action on an unsaved instance,
`check_access` keeps the model-level sentinel, which answers for any row of
the type. A constructed instance can carry a stored row's primary key
(`Model(pk=x)`, a deserialized object) and assert relations through
`proposed_relationships()`. Only `check_candidate(action)` asks about those
proposed relations for other actions. `check_permission()` names a
stored row; it does not ask about a candidate.
Object and subject resolution read Django metadata through the instance, so
lazy wrappers such as `AuthenticationMiddleware`'s `request.user` retain the
wrapped model's resource type, ID attribute and subject relation.
`REBAC_TYPE_PREFIX` applies when model metadata, configured
User/Group/anonymous types, or decorators generate identity. Already canonical
`ObjectRef` and `SubjectRef` values retain their wire types unchanged.

### Compiled permissions — the LocalBackend read path

`LocalBackend` answers every persisted read from one compiler: checks,
queryset scopes, `accessible()`, `lookup_subjects()`, field gates and bulk
guards. A permission is compiled to a Django `Q` predicate over the
application's own tables and the relationship table, and the database
evaluates it when the statement runs. Field-, attribute- and const-backed
relations are read from the model columns; stored relations are read from
tuples. Nothing is built, rebuilt or verified: a model write or a tuple write
is visible to the next read. Inside an evaluator scope, a decision the
evaluator keeps (a check answer, field visibility, a constant-arm witness)
follows the decision-cache rules of
[the per-request evaluator](#permissionevaluator--per-request-check-cache):
none is kept inside a transaction, for a fact a model column backs, or while
the schema declares an expiring relation, and a tuple write through the
library discards it. The schema walker (`rebac.schema.walker`) remains
for `check_new`, which evaluates a row that does not exist yet.

The implementation is the package `rebac.compile`: `program` (the recursive
components of a policy's dependency graph, which `rebac.schema.graph` builds),
`predicate` (the compiler), `conditions` and `formulas` (caveats), `read` (the
operations) and `evaluate` (what an undecided check still needs).
`rebac.watch` holds the map of the columns a policy reads, for the write gates.

#### Tables

The library stores no row per application row. Its tables are:

| Models | Content |
|---|---|
| `SchemaDefinition`, `SchemaRelation`, `SchemaPermission`, `SchemaCaveat` | The schema baseline (Tier 1). |
| `PackageManagedRecord` | Provenance of the baseline rows. |
| `SchemaOverride` | Runtime overrides (Tier 2). |
| `Relationship`; `RelationshipRegistry` with `RebacResource` | Stored tuples (Tier 3). Both shapes have tables; the active storage mode decides which one holds the tuples. |
| `SchemaGeneration` | One row (`pk=1`) with one column, `revision`: the published policy revision. An empty value means that no policy is published. |
| `PermissionAuditEvent` | Audit events. |

#### The predicate

The compiler has one entry point, `Compiler.holds(key, at, bound)`. `key` is
`(resource_type, name)`: a relation or a permission. `at` says where the
object is in the statement being built. `bound` is `LOWER` or `UPPER`
(see [Bounds](#bounds)). The result is a `Q` whose value is never `NULL`.

An object is an identity expression, never "a row of its model":

```
At(resource_type, ref, key, row)
  ref   an expression in the current query: a column, an OuterRef, a value
  key   the model field ref is a value of; None when ref is a wire id
  row   True when the current query's own row is the object
```

A queryset scope evaluates the predicate at the model's identity column with
`row=True`. A point check evaluates it at a wire id bound as a parameter, so
an object that exists only in tuples takes part in grants and in exclusions
without a model row. Membership of such a statement constant is an `EXISTS`
with an equality on the key, so the database looks up one row or one
resource's tuples instead of building the set of every qualifying object.

A model column is never converted. Where a tuple column meets a model column,
the tuple column is converted with `identity_codec(...).to_column()` inside
the tuple subquery; a wire id that is not a canonical identity of that model
becomes `NULL` and matches nothing. A foreign key with `to_field`, or a model
with `Meta.rebac_id_attr`, is joined through the field it refers to. Two
tuple columns are compared as text. Identity codecs support integer, text and
UUID fields; `rebac.E014` reports a field whose identity cannot be compared
with stored tuples.

Each construct reads exactly one kind of source:

| Construct | Source | Predicate |
|---|---|---|
| Stored relation | tuples | The object is the resource of a live tuple of the relation whose subject admits the actor. |
| Field-backed relation | model columns | The backing path, with its filters in the same `filter()`, reaches a subject row that admits the actor. |
| Attribute-backed relation | the subject model | The object is the container named by a column value of a subject row that admits the actor. A fixed `resource`/`value` binding owns that one container; other ids of the type are read from tuples. |
| Const-backed relation | none | The fixed target admits the actor. Filters are tested on the object's row. |
| Arrow `via->p` | as `via` | The same test, where "admits the actor" is "the actor holds `p` on the subject". The arrow follows the subject's object, whatever relation suffix a declared subject shape carries. |
| `authenticated`, `anonymous` | none | A constant decided from the actor. |
| `+` | | The union of the operands at the same object. |
| `&` | | `AND`. |
| `-` | | `left AND NOT right`, with `right` compiled at the opposite bound. |

A tuple is live when it has no expiry or, on a relation declared `with
expiration`, when `expires_at` is later than the statement's clock. Its
subject shape and caveat name must match one declared allowed-subject
alternative. Its subject admits the actor when the subject is:

- the actor itself, for an actor without a relation suffix;
- the wildcard of the actor's type, when the relation declares it and the
  actor has no relation suffix, except in the required right intersection operand or excluded
  expressions, where it also covers qualified actors of the same type;
- a subject set `T:s#rel`, when the actor holds `rel` on `T:s`.

A subject-set actor `T:s#rel` holds the declared relation or permission `rel` on `T:s`,
without a stored tuple. This base case applies on every path: direct checks,
computed permissions, arrows and exclusions. It does not grant a different
relation or an object of another type or id.

The third case is the arrow mechanism applied to a relation. Where the set
is a stored relation, membership is compiled as a tuple-table predicate
inside the same statement; nested sets are a recursive CTE followed to a fixed
point. Residual caveat provenance uses an iterative worklist over reached
(object, relation) nodes, memoizing each node and propagating changes to its
predecessors. Chain length does not grow the Python stack. A profile prunes a
component only if it has no key for it and all external seeds are decidable
from stored membership.

Stored closures carry the full type/id/relation key. The active relationship
layout owns their entering step through its queryset's `_wire_entering()` method;
the compiler asks `active_relationship_model()` for that queryset and uses its
`frontier_fields()` declaration. Denormalized bounds and SQLite registry lower
bounds share the typed wire join on the base layout queryset, letting a small work
table drive SQLite's composite subject index. PostgreSQL registry bounds and
other vendors' registry upper bounds also carry
the resource foreign key and join it to the next tuple's subject foreign key,
always joining the subject relation too. Equal foreign keys identify the same
`RebacResource` row, so the layout's wire projection takes the incoming subject's
type and id from the frontier. PostgreSQL reads the new resource identity through
a scalar primary-key probe; ordinary seeds and point reads join their endpoints
as described under Statement shape. Constant typed seeds and point reads also
probe their native endpoint by the complete registry type/id key. Empty estimates
cannot turn those lookups into repeated scans of the identity table.

A planner fence covers the native registry step's resource-type expression:
a Django `Case` returns that type when the already-joined foreign keys match.
This preserves the type check while keeping cold estimates from putting a broad
registry type scan inside every hop. The fence stays in eligibility; components
spanning multiple relations project the original typed resource column, retaining
PostgreSQL's recursive `UNION` column types. Relation and subject-relation predicates
remain outside the fence, available to the indexes even when many unrelated
grants name each reached group. Singleton steps reuse the frontier's type and
explicitly constrain it to the component's type; the bounded recursive lookup
estimate keeps enclosing caveat queries on indexed subject lookups.
Neither bound materializes the whole edge component for repeated scans at each
step. Retained PostgreSQL plan guards bound edge/identity visits for cold and
analyzed 3,000-group conditional chains and for unrelated incoming grants with
either a different relation or a different subject relation. The empty-frontier
guard has a transaction-local statement timeout so a bad plan fails in seconds.
On PostgreSQL and SQLite, the layout also fences the expiry check: otherwise SQLite can
start every hop from the expiry index's broad NULL range. Native subject and
relation index conditions stay exposed. Fixed relation names use equal lower
and upper bounds on SQLite, with the same collation and NULL behavior as equality.
This prevents an embedded listing from substituting an automatic index over
relation/caveat/qualifier fields that omits the frontier's subject key. SQLite
guards cover point checks and embedded listings and require a frontier-driven
indexed lookup for denormalized closures and native registry upper bounds;
registry lower bounds retain the parent's typed wire plan.
When a component contains one relation, its seeds and edges already fix the
type and relation, so the result normally omits that redundant filter. It would
make PostgreSQL underestimate the closure and repeatedly scan it in child
scopes. Upper bounds retain the filter: their smaller estimate
keeps anti-membership on indexed banned-tuple probes instead of scanning all
candidate bans for each caller. Components spanning several relations always
select the requested type and relation from the typed result.

The compiler reads model rows through `_base_manager` and applies no
application filter, so soft-deleted rows are read like any other.

Override composition is `((baseline ∪ extends) − disables) & tightens`. The
composition module keeps each contributing override's deadline on its tagged
arm or operand, and the plain `compose()` derives from that same
implementation. The policy is compiled from the baseline and every extend,
loosen, disable and tighten row, expired rows included, and the statement
evaluates the deadline: an extended or loosened arm is `arm AND now <
deadline`; a disabled or tightened site is the identity from its deadline on.
A recaveat override replaces a CEL expression, which SQL cannot select, so
the expression in force is chosen when the policy is prepared and the
statement is fenced to the interval in which that choice holds.

#### Bounds

Every predicate is compiled as a lower bound or an upper bound of the true
set. A lower bound leaves out what SQL cannot decide: a tuple whose caveat is
undecided, a chain longer than the depth bound. An upper bound keeps it.
Negation swaps the bounds: in `left - right`, `right` is compiled at the
bound opposite to that of `left`. **Only a lower bound authorizes.** An
approximation therefore never grants, on either side of an exclusion.

Where neither a caveat nor a recursion is in reach of a permission, the two
bounds select the same objects.

#### Statement shape

Given the same policy, reader, facts, clock, vendor and query, changing
`PYTHONHASHSEED` must preserve the SQL bytes, ordered typed parameters and
template keys. Keep declared operand order and register definitions after
their dependencies. Sort candidate ID sets and unordered action sets before
they choose batches, projections or the first use of a shared statement.

- **PostgreSQL lifts row-independent fixed-target checks into id sets.**
  Equal compiled SQL and parameters share one definition, with the explicit
  candidate-conversion materialization choice also part of its identity.
  Field-arrow target sets with equal SQL already used this sharing before the
  fixed-target lift. Fixed-target checks
  reuse an `EXISTS` body's constant projection, or select the policy singleton
  for a compound predicate, never a universe of resource rows. The predicate
  memo still owns bounds, recursion paths, polarity, convergence and wildcard
  constraints before registration. Equal resulting SQL and parameters can share
  across those contexts and across actors, including wildcard bodies with no
  actor parameter. Target tags and deadlines retain their SQL and parameter
  identity. Atomic registration compares the whole dependency binding; an
  incompatible binding keeps its nested definitions. Placement declines when
  a nested definition shadows a name, leaving its binding intact.
  Source filters and override guards stay at each use. Correlated actor
  projections and recursive components retain their existing shapes. The
  predicate memo, witnesses, profiles, reach choices and policy fences keep
  their existing decisions. SQLite and MySQL retain their SQL unchanged.
- **In a compiled scope, direct stored relations of one union share a lookup
  when their shapes match.** The key is the resource type, the complete allowed-subject
  shapes (including caveat names and wildcards), and `with_expiration`. Each relation's
  actor-profile pruning runs first; only equal surviving shapes share
  `relation__in=(...)`. A relation is eligible only when exactly one union arm
  in the program names it, counting every declared target of a polymorphic
  arrow too. Relations shared by
  different unions retain their own shared id sets. This eligibility is computed
  once for the program. Fully pruned relations contribute no lookup. This also
  applies to a union inside an exclusion, with its existing bound and polarity.
  Recursive stored components, tagged arms, reflexive subject-set seeds,
  built-in names and permission aliases stay separate. Logical relation identities,
  memo keys, caches, own witnesses, reach questions and introspection do not change:
  `(a + b) & a` still denies an actor holding only `b`. Thirty same-shape
  direct relations compile to one direct relationship lookup, plus any
  recursive subject-set seed and step reads. This is SQL generation only;
  the optional bounded walk keeps its own proof path. Correlated row conditions
  keep one `EXISTS` per relation instead of applying this grouping.
- **One PostgreSQL assembly rule owns placement and materialization.** A tuple
  identity conversion requests `MATERIALIZED` for the statement's model
  candidates (`At.candidates`), in either layout and for ungrouped relations too.
  Its projected column avoids repeating the guard in the enclosing semi-join.
  Besides this model-candidate conversion, only a compiled read's uncorrelated
  scope membership requests `MATERIALIZED` (below). Shared targets
  retain the planner's default, which already materializes a multiply referenced
  CTE on PostgreSQL. Singly referenced ordinary id sets are written at their reference
  using their frozen Django SQL and parameter positions. Explicit materialization
  choices, application CTEs and policy fences retain their definitions through
  an explicit keep-set. Nested conversions and identity bridges acquire no
  fence merely for converting identities: single-use chains are placed before
  planning, avoiding repeated expansion without reinstating a fence at every
  arrow depth. PostgreSQL placement does not multiply text and is not subject
  to SQLite's copy-size limits; ambiguous bindings or dependencies retain their
  named definitions. Other vendors keep their existing assembly rules.
- **A compiled PostgreSQL read builds each uncorrelated readable set once.** A
  compiled scope with no candidate probe, candidate slots or correlated subject
  operand is one `MATERIALIZED` id set, and its membership selects from that set. Inline,
  PostgreSQL may plan the membership as a semi-join's rescanned inner side and
  rebuild the readable union for every outer row; a nested read of a related
  model's scope (a message filtered to readable threads) took minutes instead of
  milliseconds. The id set is the same rows: only its placement changes. The
  policy fence filters the selection from the set and stays the statement's
  one shared definition. A materialized set is not probed per outer row, so a
  read with `LIMIT` or a selective non-identity filter builds the whole readable
  set; measured paginated inbox lists stayed within noise, and small literal
  identity filters keep the candidate probe. Writes, candidate probes, slots,
  correlated operands and a keys lowering, with its own inline structure and
  size contracts, keep their shapes; a keys fallback to the compiled template
  is materialized. Other vendors keep their shapes.
- **PostgreSQL reads each ordinary registry endpoint through one join.**
  The wire type and id share that endpoint's `RebacResource` row, so the
  canonical conversion guard reads a column rather than repeating scalar
  primary-key probes. A positive typed point lookup already establishes its
  endpoint; that endpoint is projected from the known values without another
  join. When the resource is such a typed point, its unknown subject endpoint
  retains bounded scalar primary-key probes at empty-table estimates. Other
  endpoints constrained only under disjunction or negation still join.
  Recursive seeds, entering edges and candidate-caveat reads keep
  their bounded probe plans even after empty-table statistics. Conversion still belongs to the identity codec;
  malformed and out-of-range stored ids never name a native model row.
- **A disjunction over a row is one semi-join against a union of id sets.** Each arm is
  a queryset of the model's identities and the arms are united, so no `OR` is
  left above a subquery of the row's model. At an identity that is not a row
  (a tuple column, a parameter) the arms are joined with `OR`. PostgreSQL
  restricted model candidates with a unique identity also keep `OR` on the
  candidate row: enumerating the model in every union arm would discard the
  candidate restriction. Arrow targets remain shared id sets; a multi-valued
  source path checks the candidate's identity in its own `EXISTS`.
- **A negated disjunction is a conjunction of `NOT EXISTS`**, one per arm
  or eligible direct-relation group.
  `NOT IN` is never emitted.
- **Membership is two-valued.** PostgreSQL uses an `EXISTS` semi-join for
  converted references and unfenced converted id sets: equality rejects NULL
  without separately evaluating the conversion to test it for NULL. Other plain column references keep
  `ref IS NOT NULL AND ref IN (…)`, with NULL rejected at the id set's projected
  column. Candidate conversion is therefore computed once inside its materialized
  CTE. Keeping plain membership as `IN` also preserves hashed subplans without
  expanding nested endpoint joins into the planner's join search. Other vendors
  use the same membership owner to reject NULL at the projected set column;
  constructing a tuple identity set does not decide NULL membership. Where `ref` is a point check's resource
  id, a parameter bound to an `ObjectRef`'s id, which is never `None`, the test
  is decided while compiling and not sent: PostgreSQL cannot type a parameter
  tested for NULL under server-side binding.
- **Small PostgreSQL scopes can check the candidate row by identity.** The
  scoped identity must be non-null and unique, on a base table or inner join.
  A mandatory integer/string equality or literal `IN` qualifies only on that
  identity or another unique, non-null field of the same alias. The probe limit
  is four literals, separate from the 256-identity slot limit: default-JIT
  measurements of recursive field paths cross the JIT threshold at sixteen,
  with eight already close to it. Larger identity lists keep the existing slot
  shape, including its union of model ids. On PostgreSQL, each membership in
  a union of the slotted row's ids keeps only the slots: the filter sits on
  the membership, beside the union rather than in its definition, so the
  planner can push it into the arms. Unbounded, the union enumerates every
  readable row, and a nested loop over the slots can rebuild it once per
  slot. Writes keep the unfiltered union. An equality to a column qualifies
  only when its alias is in Django's `external_aliases`, not merely different
  from the scoped alias. This keeps genuinely correlated child reads indexed.
  One measured exception admits `RelatedIn` over at most eight parent ids for
  a foreign key to a mapped resource. It bounds parents, not child fan-out;
  ordinary nonunique literal filters, including content-type selectors, retain
  the base shape. The exception wins with default JIT in both broad- and
  selective-actor fixtures, although the broad child probe itself may use JIT.
  The lookup is a planning hint, never a proof of permission. The probe checks
  the same unique row, retaining the fence, bounds, actor, overrides and
  generic-type proof. It keeps row disjunctions and separate multi-valued source
  probes; arrow targets remain shared id sets. Django's
  `Coalesce(predicate, False)` keeps target memberships from being pulled into
  parameterized semi-joins inside candidate and exclusion probes. Grouping by
  the unique candidate identity and projecting `Count("*")` preserves existence
  and prevents an AlternativeSubPlan over the whole source model. No nested
  target gains `MATERIALIZED`. The template key includes the carrying aliases
  and candidate column; local aliases are renamed before adding that column.
  No permission SQL is parsed or rewritten for this specialization.
  **Only a correlated subquery wraps scope membership in COALESCE.** There,
  when no candidate probe applies, `COALESCE(ref IN ids, FALSE)` keeps the
  uncorrelated set hashable instead of a semi-join rescanned per outer row.
  Top-level and uncorrelated nested membership keep their semi-join, which
  reads the set once even when it exceeds hash memory. The wrap depends on the
  estimated set fitting `work_mem × hash_mem_multiplier`: above it, PostgreSQL
  plans a plain SubPlan that rescans the set per row.
  Nullable or nonunique identities, outer-joined columns, other expressions,
  write owners and other vendors retain their existing paths. An all-row
  permission still tests only its policy fence. SQLite SQL is unchanged.
- **An arm over a multi-valued path is its own subquery.** A path or filter
  that crosses a reverse or many-to-many relation never shares its join with
  another arm. An arm over a single-valued path is inlined into the caller's
  filter when the object is the row. Within one backing, the path and its
  filters stay in one `filter()` call, hence one join.
- **A conjunct that nests a subquery goes last.** SQLite measures an
  expression's depth through its subqueries, and a chain of `AND` is
  left-deep.

No raw SQL, trigger, database function or hand-written statement is used,
with two deliberate exceptions, in both of which the SQL is Django's own:

1. **Kept statements.** A permission statement is compiled by Django once,
   through `compiler.as_sql()`, and kept as frozen body and ordered id-set and
   policy-fence definition SQL/parameter tuples with placeholders. A custom
   expression embeds the body and registers its definitions with the selecting statement
   (see [Kept statements and the policy fence](#kept-statements-and-the-policy-fence)).
   django-cte assembles the definitions into the outer prefix (see
   [Inline permission scopes](#inline-permission-scopes)). PostgreSQL single-use
   id sets are written at their reference using those same compiled bodies and
   ordered parameters; shared sets and fences retain their named definitions.
2. **The identity conversion's guard.** `codec.to_wire()` and
   `codec.to_column()` wrap an expression in a validity check that reads it
   about ten times and depends only on the identity field, the direction and
   the connection. Django compiles that guard once around a placeholder; each
   use compiles its own expression once and takes the placeholder's
   positions. Public canonical-identity behavior is covered by
   `spec/test_security_relationships.py`; the old SQL-cache unit pins are retired.

#### Inline permission scopes

A queryset scope is one SQL predicate. Field- and attribute-backed arrows
select their targets through subqueries. A constant arrow such as
`admin->member` is an uncorrelated subquery; its result remains inside the
statement. Subject-set membership is a tuple-table predicate; nested groups
are a recursive CTE followed to a fixed point, data cycles included. Other
recursive paths are bounded by `REBAC_DEPTH_LIMIT`. No arrow target,
hierarchy row, fixed object or actor membership is selected into Python
while building or rendering a scope. The exception is Boolean answers that
choose the statement: inside an evaluator scope, preparation decides the
permission's own and inherited constant arms (below). With
`REBAC_CONSTANT_ARM_REACH`, preparation also decides
[fixed-target questions in granting reach](#constant-arms-in-reach). No target
ids or memberships are returned by those probes. The statement reads tuples
and backing rows in its own database snapshot.

A policy reaches the same id set (an arrow's targets, a subject set's members)
from many arms: a permission named by several others, a type reached through
several arrows. The compiler builds each node once per statement, whatever
arm reaches it, unless a recursion or alias cycle in its reach makes the path
matter. Each distinct uncorrelated id set (its SQL and parameters) is one CTE
of the statement, built with django-cte, and every occurrence selects from its
name; the statement's root attaches them alongside its policy fences. Django
resolves a selection from a name, not the id set, inside every enclosing
`filter()`, so building a statement does not
re-resolve its id sets at every level. A statement therefore grows with the
number of distinct id sets in reach, not with the number of paths to them.
A kept template is independent of the actor's id; sharing in the final statement
depends on equal bound parameters across its whole dependency binding. Equal
bindings can share across actors. An id set that reads
a CTE of the query it sits in (a recursive closure's own rows) stays in place.

REBAC queryset SELECT roots collect the uncorrelated id sets of embedded
scopes into one outer `WITH RECURSIVE`, in dependency order. A plain Django
root opts in with `share_id_sets(queryset)`, including a queryset made with
django-cte's `with_cte`. The helper returns a clone, changes SQL assembly only,
and neither grants access nor resolves an actor. Unhooked plain roots and
INSERT, UPDATE and DELETE statements keep nested definitions. No process-wide
Django compiler patch is installed. `RootQuery.get_compiler` and
`_BypassAuditQuery.get_compiler`, through `outer_compiler_mixin`, install the
statement and audit compiler mixins. `share_id_sets` installs the root hook on
its clone; REBAC querysets already have it. For example:
`rows = share_id_sets(with_cte(report_cte, select=rows))`.
Aggregate wrappers that Django constructs separately retain the inner query's
boundary. Every embedded REBAC subquery gives its plain outer query an execution
owner, whether actor-scoped or bypassed. Aggregate execution and render-time
field-read/scope preparation run under isolation, as do these plain roots.
Internal point, batched-point, constant-witness and policy-fence probes use the
same shared root; when executed
during compilation they are isolated from the outer collector. Pickling a plain
opted-in queryset or its query preserves this SQL assembly opt-in when the root
contains no embedded permission scope, including when combined with `with_cte`.
Embedded scopes retain backend state that cannot be pickled (a thread lock).
REBAC queryset serialization still strips authority as described under the
manager surface. Django's Query-class swaps for `update()`/`delete()` drop the
sharing opt-in; write statements retain nested definitions.

On databases without `update_can_self_select`, an inline permission scope
inside UPDATE or DELETE selects from a distinct id-set CTE. Django compiles
both the projection and its selection; DISTINCT prevents MySQL from merging
the target-table read into the write (error 1093). The same boundary remains
when wide statements write their id sets in place. PostgreSQL and SQLite
retain their existing scope statements.

Execution ownership covers plain `Query` roots and django-cte JIT mixtures of
them. It does not rebase arbitrary custom Query subclasses, or detect a custom
plain manager that embeds only a `queryset_filter()` predicate. If consumer code
executes such a root while another statement is compiling, it can register id
sets with the wrong collector and fail with a missing-CTE error. Consumers that
execute queries during compilation must isolate that execution or opt its
SELECT root into `share_id_sets()`; no global Django hook closes this gap.

Id-set names are `rebac_ids_<16 hex>`, with leading underscores added to avoid
model-table collisions. Before freezing an id-set body, Django resolves a clone
against a fresh, empty outer query, assigning compact subquery aliases to its
tables, UNION branches and local recursive helpers. That outer query is fixed,
independent of embedding depth, so equal bodies still have equal signatures.
Parametric statements use a prefix of the SQL-template signature, including
its non-actor parameters; actor and clock placeholders retain the same names
when bound. Non-parametric enumeration statements use a 16-digit hexadecimal
ordinal within their compiler instead: their already bound actor and clock
values must not change SQL text. These statements execute as separate roots,
rather than sharing their sets across permission embeddings.
The collector compares full template signatures and bound parameters. Equal
bindings share a definition; a second binding of the same template keeps its
nested `WITH`, shadowing the outer names. A name collision between different
templates raises `SchemaError`.
A one-object recursive closure is row-independent and is registered as an id
set; its recursive helper stays inside that definition. Correlated recursive
helpers stay at their original boundary. Existing application CTEs follow the
collected id sets in the outer prefix, with positional parameters in that order.

**Id sets written in place on SQLite 3.54 and later, and MySQL.** MySQL 8.4.13
also refuses wide CTE expansions (error 4169). The same bounded assembly owner
writes their Django-compiled bodies in place, with MySQL's identifier quoting;
policy fences read the generation table directly. PostgreSQL and older SQLite
keep their existing statements.
The 900/8,000-cursor and 2 MB thresholds below are calibrated for SQLite;
their use on MySQL is verified by the specification, not a measurement of
MySQL's expansion ceiling.
SQLite 3.54 copies a CTE
at every FROM item that names it, and refuses a statement (`VIEWs and/or
subqueries nested too deep`) when the cursors it has allocated reach
`SQLITE_LIMIT_EXPR_DEPTH` as it resolves a CTE's name: 1,000 on a standard
build. A statement that names no CTE is not held to that count. On those
versions `rebac.compile.ctes.assemble` counts from the text what a statement
unfolds to: the FROM items of each text, and at each one that names an id set,
that definition's count again. For the text the library writes this is SQLite's
own count. From 900 it writes every id set where it is named, as a subquery under
the alias the name had, and no `WITH` for them. Values are bound in the order of
the text: a set written at three places binds its values three times.
Fences always read `SchemaGeneration` directly on these versions, at every size;
`rebac.compile.ctes.counts_cte_copies` owns the version decision for both paths.
Application CTEs keep their names, with the id sets they read written into
them. The count is taken for each `WITH` the library would write: a
statement's root, or alone the scope of a write and each scope under a root
that does not share id sets. A second binding of sets the statement already
names (another actor's scope in the same statement) is written in place at any
size, because the statement around it cannot be rewritten once a nested `WITH`
defines its names again. A statement under 900 keeps its CTEs unless it is a
second binding. Older SQLite and databases other than MySQL retain their
existing assembly. The statement stays as it is written, for the database to
refuse, past 8,000 cursors or 2,000,000
characters in place: each copy of a set repeats its cursors and its text, and
SQLite takes seconds and half a gigabyte to prepare 12,000 cursors written this
way. A recursive helper keeps its name in either form. The assembler uses
the same cursor budget even if the connection lowers the limit. See
[Known limits](#known-limits).

**Named debt: django-cte statement adapter.** `rebac.compile.ctes` is the only
module that uses django-cte's private API. It owns JIT mixin construction,
`CTECompiler` ordering and the bypass of its prefix renderer, `_with_ctes`,
`_ignore_with_col_aliases`, and the application-CTE compilation loop adapted
from `generate_cte_sql` (including `QJoin`/empty-left-join handling). Frozen
Django-produced bodies still go through public `CTE`/`with_cte` for prefix
rendering. django-cte is constrained to `>=5.0.1,<5.1`, tested on 5.0.1.
The source-snapshot and compiler-MRO unit pins were retired with the legacy
suite; public read behavior is observed in `spec/test_read_surfaces.py` and
`spec/test_databases.py`. On each assembled-SQL cache
miss, a runtime guard verifies definition order, parameter order and the
unchanged body suffix, raising `SchemaError` if django-cte changes that contract.
The minimal upstream seam needed is a public, per-query compilation
wrapper that receives a callable for compiling the SELECT body without its
WITH prefix and the already compiled application CTE definitions, and can
prepend additional definitions discovered while compiling that body. django-cte
would retain ownership of alias handling, empty-CTE behavior, EXPLAIN and prefix
rendering. [django-cte issue #154](https://github.com/dimagi/django-cte/issues/154)
tracks this seam as the exit path for the adapter debt.

A constant arrow or constant relation without filters (`admin->member` over
`rebac:const=admin`) names one fixed object, so it holds on every object of
its type or on none. A permission's constant arms are those that are
disjuncts of its expression, directly or through permissions of the same
type that its union names; an operand of `&` or `-` is not one. Inside an
evaluator scope, a witness statement decides whether the actor holds one
(`rebac.compile.read._constant_witness`):

- A scope of an actor who holds one is the statement of the constant arms
  alone, a gate that admits every row, which evaluates them again when it
  runs. A point check (`check_access`) of that actor is answered by the
  witness statement, decided at that check.
- The witness decides each constant arm as its own statement, and the
  permission holds when one arm does. Arms that name the same fixed object
  compile the same statement, so permissions whose arms overlap share their
  answers: a read whose arms were all decided by an earlier read runs no
  witness.
- The evaluator remembers each arm's answer for the rest of the scope, per actor,
  database alias and distinct arm statement. Keeping it is allowed where the
  decision cache may keep a decision about every type the arms name
  (`_backend_cache_key`; see
  [the per-request evaluator](#permissionevaluator--per-request-check-cache))
  and the call states no `consistency` or `at_zookie`; a tuple write through
  the library changes that key.
- A remembered `True` serves only where keeping is allowed and the key is
  unchanged; elsewhere the witness is decided again at each scope build and
  point check.
- A remembered `False` serves in every context. Where keeping is allowed, a
  scope statement then compiles the constant arms as false at the lower
  bound, so the union branch that listed every row of the model is not in
  it. Elsewhere it only selects the policy's statement, which evaluates the
  arms itself, so the answer stays exact whatever changes later, and no
  witness runs again. A point check never leaves the arms out, in either
  bound.

A kept answer only chooses the statement: a `True` chooses a statement that
evaluates the arms when it runs, and leaving the arms out only narrows a
lower bound, so an answer that went stale within the scope narrows a read
and never widens it. Outside an evaluator scope, under a caveat context, in
bulk checks, subject lookups, `grants_all()` and the enumeration of ids that
no model row carries, the statement keeps every arm.

Inside an evaluator scope, positive, untagged single-valued field arrows can
also witness their targets' constant arms. The compile program keeps this
reachability per policy; scope construction does not walk it again. Own and
inherited witnesses, when both are pending, share one SELECT, deduplicated by
statement, and reuse the operation's prepared caveat verdicts. With `REBAC_CONSTANT_ARM_REACH` off, a read
with no own witness pays at most one additional first-read statement per evaluator scope; subsequent reads pay
none, including inside transactions and in schemas with expiration. With the setting on, pending reach
questions add a second statement to that first read (see
[constant arms in reach](#constant-arms-in-reach)).
If `check_access()` first caches a negative own witness, a subsequent list read
can still need an inherited probe: the first list costs two statements (probe
and data), and a repeat list costs one. A cached positive own witness skips
pending inherited probes.

An inherited positive witness chooses its target's constant-arm recheck alone
at the lower bound, with live target membership a top-level conjunct. The
remaining target grants are not compiled into that statement. Inherited
positives survive library tuple writes, even for fresh querysets in the same
scope. After a library role revoke, a fresh child read can return `[]` despite
other target grants. Results can depend on read order: an own-witness read of
the target re-decides the shared entry after the write, so a later child read
can see those other grants. This explicit staleness contract only denies,
never admits extra rows. A fresh evaluator scope decides again and returns
the exact ordinary result, including all other grants. Out-of-band revocation
can narrow both own and inherited witnesses.

**A covered read admits every row** (`CONS.covered-read-scope`). A read of
the model's read action (`Meta.rebac_default_action`) is covered when the
actor's own constant arm grants it, or when its positive witnesses grant
every row whose fields resolve (`CompileProgram.covered`): a single-valued,
unfiltered field arrow covers the rows it resolves to a witnessed (or itself
covered) target, a union covers what either side covers, an intersection
what both cover, and an exclusion, stored relation, tagged subtree or
recursion nothing. A target whose permission is only constant arms is
already its constant check and has no witness, so it covers nothing. The read is covered when its covered arms include every
field arm its expression names. Inside the evaluator scope that decided the
witnesses it compiles to the policy fence alone, in set and per-row form
(`COST.covered-read`), and reads no relationship, constant arm or target row.
This is a deliberate exception to the policy result and to "only denies,
never admits extra rows":

- rows whose fields resolve to none of the named targets (a null or dangling
  foreign key, an empty, missing or other-type generic parent, also further
  along a covered chain) are visible to that actor, though the policy leaves
  them out for everyone else and outside an evaluator scope;
- the witnesses are decided once per evaluator (`evaluator_scope()`), so a
  revocation, by library write or out of band, applies to reads compiled under
  the next evaluator. Reusing one evaluator across scopes reuses its answers.

**A covered arm is its link's existence test.** A read the witnesses do not
cover still folds each covered target in positive position (a union or
intersection operand, the kept side of an exclusion; discovery follows
`inherited_targets(positive=True)`): a field arm to it compiles to `fk IS NOT
NULL`, or for a generic field its content type and a live object id, with no
target set. Every other route to that target (stored-tuple, subject-set,
fixed-target and lineage arms, same-type references) and every arm in negated
position stays exact. A target covered through its own field arms brings
their exception rows along: the target row counts as readable though its own
link is empty. Shared id-set definitions key the covered targets they reach,
so a fold never serves another actor or evaluator.

A queryset pinned under one evaluator and evaluated under another or outside
any rechecks the constant arms in its statement, as below. Bounded candidate
reads (`held`, `held_many`) of the read action are covered like list reads.
Other actions, write and delete guards, reads inside a model write, single
point checks (`check`, `decision`, also with `REBAC_CHECK_ROW_SCOPE`), caveat
contexts and reads outside an evaluator scope keep the exact policy, so an
admin can list a row with an unresolved arrow that a single check of it
denies.

Negative inherited witnesses keep the complete ordinary statement, without
folding its arms. Inherited answers are scope-local plan choices, retained even
where decision caching is disabled: outside a covered read, a positive choice
still rechecks the grant in the executing statement, and a negative choice evaluates every arm. Own
witnesses retain their existing freshness rules. If an own witness already
selects an all-row gate, no pending inherited witnesses are decided.
Compile-time TRUE/FALSE targets retain the compiler's ordinary handling,
including `fk IS NOT NULL` for TRUE. Targets whose ordinary lower bound
folds to TRUE for the actor's shape are never witnessed, including compound
Boolean expressions; dangling FK values therefore retain the ordinary result.

A queryset scope pins its policy, caveat verdicts and constant-arm witness
when the queryset owner builds the scope. Rendering the predicate performs no
database read, the first time or any later time, alone, embedded, or as an
operand of a combined query that reaches the compiler without its queryset
owner; there is no render-time preparation to fall back on. Four exceptions do
database work at render, outside a prepared scope: (a) `permission_expression`
reads the policy and the caveat-verdict rows, and inside an evaluator scope
decides the constant-arm witness, when its SQL is compiled, by design. This scope
construction is isolated; the resulting predicate compiles into the enclosing
statement's collector; (b) the
field-read guard reads the schema revision and may run row-independent field
permission probes when an actor-scoped subquery renders inside a plain outer
query; these executions own their collector and clock; (c) the
embedded-bypass audit, when enabled, writes at render for a statement whose query class REBAC
does not hook (see [Bypass audit granularity](#with_actor-vs-sudo--distinct-verbs));
(d) a REBAC queryset that Django resolves only while compiling the outer
statement (a `Subquery` in `ORDER BY`, a REBAC `Subquery` as an INSERT value)
builds its scope then, reading the schema revision, unless an evaluator scope
pins it, and the caveat-verdict rows, and deciding the constant-arm witness
inside an evaluator scope; so does (e) an embedded queryset that pins nothing of
its own, compiled by a statement that decides it for another actor or bypass
than the one it was built for (below). A new
caveat instance is absent from an already prepared lower bound; a newly
built scope sees it. Likewise, a scope prepared with the constant arms left
out (a kept `False`) leaves them out when it renders after a tuple write that
grants one; a scope built after a tuple write through the library decides the
witness again. Point checks retain their content-type preparation for
generic backings and prepare caveat verdicts before the SQL statement.

A scoped read that names the identities it reads is bounded to them. When the
resolved query requires, on a positive AND path, the model's unique native
integer identity to equal a literal or to be in a list of at most 256 distinct
literals (`filter(pk=...)`, `filter(pk__in=[...])`), the scope statement visits
only those candidate rows before applying the permission predicate; the
selecting query keeps its own filter. Any other shape (an OR, a negation, a
subquery, duplicates, a longer list) uses the general scope. A bounded
statement binds its identities as parameters, in a number of slots rounded up
to the next power of two (1, 2, 4, … 256), the spare slots repeating the last
identity. It is kept like the general scope, one statement per slot count, so a
repeated read by id compiles nothing.

Generic arms can also be omitted when the selecting query's mandatory,
non-negated AND path fixes a GenericForeignKey content-type column to literal
values (`exact`, `in`, or `isnull=True`). The proof applies only to the same
table alias as the scoped identity. It reads no rows: content-type literals
are resolved from Django's already populated ContentType cache on that alias;
an unknown mapping keeps the ordinary scope. Expressions, subqueries, OR and
negated constraints provide no proof. Identity-only constraints keep the
bounded statement above and never fetch content types.

Only positive generic arms are omitted, never an exclusion's operands below
its negative boundary. For a static proof or an exact point, this is defence
in depth: an excluded arm is false at that exact row in either polarity,
and a negation reuses that row only through its correlated identity. For a
prepared batch, positive-only omission also keeps the result a lower bound
if a row changes after its type was read. An intersection keeps both operands. The compiler
distinguishes the narrowed row in its predicate memo, so a same-type row
reached through another relation receives the full predicate. NULL and
undeclared content types leave independent grants such as `viewer` intact.
The original WHERE remains in the selecting statement; there is no presence
probe or table-wide content-type cache. The kept template includes the sorted
column/type choices and shares the statement byte budget.

`held()` and `held_many()` already receive bounded candidate ids. For generic
backings they read those rows' content types and their natural keys together,
in one exact read per 500 candidates. For each column, present targets are
intersected with every declared target the permission reaches on that column,
including every arm of a `"generic": true` relation; NULL and
undeclared types contribute no targets. If every declared target is present
on every column, the ordinary scope and its kept template are unchanged.
Otherwise, one bounded scope per chunk of at most 256 candidates omits the
positive arms outside that union of present targets. There is no split by
type vector and no vector witness. A retargeted row can lose a pruned arm,
but a live independent grant such as `viewer` still applies. This is a lower
bound on the decision statement's truth, not a snapshot of the preparation.
Rows missing at preparation retain the bulk point fallback; a row deleted
after preparation does not retry through it. Equal permissions still share
one decision. Non-generic reads keep their existing scoped chunks. Write
owners, including their SELECT-based selection and gates, do not prune.

A policy revision fence closes a scope after a new revision is published.
A scope built without an actor fails closed. Parametric permission embeddings
bind the application clock at the start of outermost hooked SELECT compilation,
so tuple expiration and timed override sites follow that instant. Enumeration's
non-parametric branches have the two instants described under [The clock](#the-clock).

##### Constant arms in reach

[Proposal 0026](./proposals/0026-constant-arms-decided-in-reach.md) implements
constant-arrow lowering behind `REBAC_CONSTANT_ARM_REACH`, an experimental
switch with default `False`. Off leaves discovery, statements and witness
counts unchanged. On prepares fixed-target Boolean answers, folds granting
arrows answered no, and selects a qualifying yes arm in a union with its
ordinary live recheck intact.

**Safety and completeness.** In a granting, non-negated lower-bound position,
replacing a constant arm by false, or retaining an actual disjunct with its
live recheck intact, is a subset of the ordinary result whatever the answer
is. Yes selection also depends on never opening a recursive alias, whose
ordinary compile can instead use a flattened form that denies a row the
opened arm admits, or a source-tagged alias reference, whose deadline is on
the reference and not on the arm found behind it. With these guards, answers
decide completeness (rows lost),
never admission. Correct current answers on unchanged data/verdicts preserve rows.
A stale no can miss a new grant; a stale yes can lose its union siblings
after revocation or expiry, until the scope ends or a fresh preparation.
The prepared map remains pinned after a write. Keeping and keying preserve the
intended choice, and position guards preserve the subset property under
composition. Existing own/inherited witness behavior is unchanged.

**Questions.** `CompileProgram` keeps the distinct sorted
`(target_type, target_name, fixed_id)` questions per scoped permission root and
decided inherited constant arms,
for arrows through valid constant backings. Discovery follows named
permissions, arrow targets and subject sets, including tags and recursion,
but never enters an exclusion's right operand, even under double subtraction.
A question found elsewhere can also occur in an excluded position; the
compiler guards each occurrence. There are no site paths or rules about
ancestors the compiler's memo forgets. Bare constant references are deferred;
their existing own/inherited handling remains. Invalid backings still raise
at the ordinary relation owner (`rebac.E009`). A backing compiled by a target
probe fails during preparation; an invalid source backing that discovery
skips still fails when the data statement renders.

Discovery runs after the own/inherited witness decisions. For each
positive inherited choice, it walks the actual `Compiler.constant_arms(key)`
expressions instead of the key's full permission: `_holds` compiles that key
as `self.constant(key)` at lower-bound dispatches outside the convergence barrier. Questions
inside those arms' targets remain. A descendant cut off by that choice is
still walked normally if another path reaches it directly; pruning one path
does not mark its omitted descendants as visited. The discovery memo includes
the decided keys and their arms. Negative or unknown decisions do not prune.
Outside the convergence barrier below, `_holds` compiles every lower-bound
occurrence of a witnessed key as its constant arms, at any negation depth.
Its full permission compiles inside that barrier, including at LOWER, or at an
upper bound, where reach answers are not read, or in compilers without the
inherited choice, such as ordinary probes and exploratory proofs. Inherited advisory retention is
unchanged: use the choices returned under that rule, not a raw cached reach
answer or a new freshness test.

`Compiler.constant_target()` compiles a fixed target's ordinary lower bound
at `At(type, Value(id), None, False)` with empty visits, no reach choices and
the root operation's verdicts. Its statement owner applies the policy fence,
with its own question key and `reads = (type,)`. A filtered constant probes the
target alone: no eliminates the whole arm; yes keeps its source filters.
A known yes remains in the map. A target that compiles to false without a
database probe stays unknown: the ordinary compiler and `_left_out` retain
their existing planner-bound decision.

Preparation first decides the own witness and its existing inherited witnesses
exactly as with the setting off. A positive own witness prepares no reach
probe and pins an empty answer map: its key and data statement are the
setting-off ones, and so is every issued statement given the same evaluator
contents. A reach answer remembered from an earlier read in the scope can
supply a current own answer, which issues fewer statements and returns the
same rows. Otherwise discovery follows those inherited choices. If no
questions remain, there is no reach batch and the scope pins no answers,
preserving the setting-off statements. This removes probes for fallback arms
that the inherited constant recheck cannot enter. Questions in the constant
arms themselves remain eligible; an equivalent current witness can supply
their answers without another statement. Remaining pending reach questions are
decided in a second batch, one SELECT with one EXISTS per distinct
SQL/parameter/actor/database signature. A current equivalent witness answer
can supply a reach answer under the existing reuse rules; only pending
questions cost that extra statement. With no own or inherited witness to
probe, reach is the only batch. Equal targets alone do not guarantee equal
signatures: a source arm's override tag can add a deadline condition. No id
or membership is selected into Python.

**Keeping.** Inside an evaluator scope without a supplied caveat context
(`context is None`, not `{}`), a fresh reach answer is always usable.
Remembered answers use the profile's keeping rule: unchanged policy, fence
and relationship generation, no explicit freshness, and no uncommitted
relationship writes by this thread on the involved aliases. Live-backed
target types are fresh-only and are probed at every preparation. An
uncovered transaction or expiration anywhere in the schema does not make an
answer unknown. An expiring exclusion inside a target can therefore leave
a remembered no stale. A fresh answer from uncommitted writes is usable now
but is not retained for reuse.

`_profile_generations` shares the keeping test between profile and reach
preparation. Profile actor eligibility and alias handling are unchanged;
reach checks its read, schema and relationship-check aliases. No evaluator,
supplied context or unprepared question means unknown and applies no new
choice. Existing own-witness and 0018 advisory-inherited retention rules
remain unchanged, even when their raw probe result is shared with reach.

**Implemented lowering.** A no applies in `_const_relation` only to an arrow
(`target is not None`), where `bound is Bound.LOWER` and `_negated == 0`,
outside convergence. With `REBAC_EVEN_EXCLUSION_FACTS=False`, every excluded
context is left alone, double subtraction included. The optional extension
below admits other LOWER occurrences outside convergence. Recursive
interiors and tagged expressions are covered. No TRUE-for-shape proof is
needed; the ordinary Boolean algebra absorbs false beside TRUE. Source
filters and other relation conditions remain on every arm that is kept.
The memo already distinguishes bounds, the relevant visit path, depth probes
and negated context; the answer map is fixed for its compiler.

**Yes selection.** In `_expression`'s unions, the same placement and convergence
guards permit selecting one unfiltered, uncaveated constant arrow answered
true, unless an own negative witness has already folded that candidate.
Its target's `_path(target_key, visits)` must be empty, so the target has the
probe's recursion context. That proof covers only recursion: the data compile
also applies the render-time profile, nested yes/no answers and the own fold,
which agree with the probe only with current facts. Open untagged, nonrecursive
same-type aliases, including those alias visits in this proof; never open an
alias already cut at this identity or a source-tagged alias reference. Retain
`&`, `-` and tagged syntax boundaries. Recursive aliases are not opened because
the ordinary compiler's flattened form can deny rows the opened arm admits.
The flattened recursive forms keep their own unions.

Select deterministically in disjunct discovery order and compile the selected
arm normally. Never replace it by TRUE: its target membership, source tag,
outer tags, deadlines, intersections, exclusions and policy fence remain live.
The union must not be TRUE for the actor's shape. As in `_find_constant_arms`,
a separate ordinary compiler at an empty identity, without a profile or
choices, proves this; its exploratory id sets never enter the data statement.
The Boolean proof is memoized per policy/actor shape when verdicts are empty,
and per compiler otherwise. This preserves `fk IS NOT NULL` and dangling
foreign keys when a compound sibling makes the whole union TRUE.

**Source deadlines (proposal 0026, G5).** Select a source-tagged arm only when its deadline
guard is implied by the policy fence: an ahead fence deadline at or before
the arm's deadline suffices. Otherwise retain the union. For example, a live
`viewer` arm beside an expired override `admin->member` must survive even
when the admin target answers yes. The target probe alone does not prove the
source override live; policies can still contain expired source tags. The
selected arm's actual guard is retained even when the fence implies it.

**Inherited choices.** Also retain the union if the candidate's target reaches
an inherited witness choice. The probe asks the ordinary target; a stale
advisory inherited positive can instead make the data statement recheck a
revoked constant arm. A fresh target yes through a fallback does not prove
that narrower recheck holds, and selecting it would drop live siblings. This
guard protects against a stale inherited choice; it is not needed when the
choice is current and the data unchanged. Inherited retention is unchanged.
Filtered or source-caveated constants do not qualify either.

Selection adds no question, statement, answer-key field or retention rule.
A pinned stale yes can deny fallback grants until a new preparation obtains
a current answer, but its live recheck never admits a revoked grant.

**Planner's bound.** A pinned no retains `_BOUND` on PostgreSQL where the
source is not one object, under the lowering guard. This uses `_left_out`'s
vendor/object conditions without requiring a profile or an exploratory
unprofiled compile. Existing one-bound algebra and relation propagation keep
one bound per id set. There is no new bound in a witness, one-object predicate
or upper bound, and none on other vendors. Excluded contexts require the optional
even-exclusion mode and its LOWER/convergence guards. Compile-time false
targets stay unknown rather than introducing a reach bound.

**Preparation and surfaces.** The map is pinned on `_Scope` beside `witness`
and `inherited`; `operation` remains unset so statement keeping and bounded
identity selection remain available. `_accessible_branches` prepares with
its branch operation and freshness flag, then passes only the answers.
For a positive own witness the map is empty and `_scope_statement` returns
`_constant_statement` directly, without a separate scope-key partition.
Prepared rendering runs no new probe. The mechanism covers concrete-actor
queryset scopes and embeddings, permission expressions, and model-row branches
of `held`, `held_many` and `accessible`. Correlated `SubjectIdentity`
projections, including named branches with concrete actors, remain deferred.
Point checks, bulk checks, subject lookups, `grants_all`, tuple-only enumeration
and non-row candidates retain their paths. Enforcement off prepares no reach
answers.

The key below includes the exact map handed to the compiler. Tests cover
every issued statement matching the switch-off path for a positive own
witness, the member's extra batch for pending questions, true-answer equality,
forced-answer subsets, pinned stale answers, excluded
placement and PostgreSQL bounds with both bindings and profiles on/off, in
both storage layouts. The proposal records the guard mutations and the
coordinator's phase-gate and benchmark evidence. Yes tests also require
changed statements, test G5 and inherited-choice equality, and cover stale
yes, aliases, recursive paths, shape-TRUE unions and dangling foreign keys.

##### Actor facts under even exclusions

[Proposal 0027](./proposals/0027-actor-facts-under-even-exclusions.md) adds
`REBAC_EVEN_EXCLUSION_FACTS`, default `False`, validated with `_bool(closed=False)`
and `rebac.E028`. It neither acquires new kinds of facts nor enables their
settings. Profiles still require `REBAC_ACTOR_PROFILES`; reach preparation
still requires `REBAC_CONSTANT_ARM_REACH`. Off preserves the previous scope
keys and fact placement, apart from the own/inherited witness gating inside
convergence below. Point checks retain their legacy profile omissions and statements.

With the mode on, profile omissions, reach no folds and guarded yes selection
can apply at `Bound.LOWER` beneath policy exclusions, outside convergence.
The bound carries polarity: only a subtraction's right operand swaps it.
The legacy `_negated` counter also counts De Morgan wrappers and diagnostics;
its numerical parity is not logical polarity. Every 0026 yes guard remains.
For `read = target_read - evidence->hidden` and
`hidden = (authenticated + anonymous) - record_read`, narrowing `record_read`
can only hide results. Zero links satisfy this every-link condition; a
readable link cannot compensate for an unreadable one.

**One convergence barrier, in both modes.** `_node` raises `_converging` around
`_flat_self_tuple` and `_flat_self_path` attempts only at UPPER with
`depth_possible`, restoring it even when the attempt declines. Their convergence
test is non-monotone in its seed and base: narrowing a LOWER operand inside
the base can enlarge the seed, make the closure converge, remove the all-rows
UPPER fallback and admit a row through an outer exclusion. In a LOWER-root
row read, profile, reach no/yes, own `_folded` nodes and inherited `witnessed`
choices cannot change these inputs. Suppressing witnesses corrects released
behavior independently of the new setting. The profile sites retain their
legacy `not self._negated` branch exactly; only the additional branch requires
`even_exclusion_facts and bound is Bound.LOWER and not self._converging`.
Consequently an UPPER point root still uses its legacy profile omissions:
that root can deny or require further depth work, never authorize a row.
Keeping rules and witness acquisition are unchanged.

Every LOWER flat form is monotone in its base and receives eligible facts.
UPPER `_flat_self_fk` has a monotone depth fallback, not a convergence test;
it and `_flat_self_userset` need no barrier. No new barrier is added to
`depth_unknown`: point compilers never receive this mode. A mode-on compiler
asserts that its public `holds` root is LOWER. The `_holds` memo includes both
`_negated > 0` and `_converging > 0` so a fact-dependent predicate cannot escape
into convergence through memo reuse.

Discovery walks `(key, polarity)` states, including odd occurrences to reach
even descendants, and collects only positive fixed-arrow questions. At a
positive decided key it follows the constant arms selected by pass 3.3; at
an odd occurrence it walks the full permission. Its memo includes the mode
and decided arms. It may collect questions inside a convergence calculation
that the compiler must ignore. The own-first batches and answer retention
are unchanged. If all questions were previously hidden under exclusions,
enabling this mode can cost one extra preparation statement.

`_Scope` pins the mode alongside its facts; `_scope_statement` appends an
explicit discriminator when on, even for an empty map. `_Operation.shape`
does not include it. Probes and proof compilers remain in the old mode.
The surfaces are concrete-actor model-row scopes and embeddings, concrete
permission expressions, `held`, `held_many` and model-row `accessible`.
Point checks, correlated subjects, tuple-only enumeration and supplied-context
enumeration keep their paths; enforcement off prepares nothing.

`_negation` treats a bare positive `_BOUND` as `_not` does: its negation is
TRUE, without a correlated `NOT EXISTS` carrying a marker that sizes no id
set. Markers inside uncorrelated id sets retain the existing algebra. Smaller
SQL does not establish an outer row estimate, join strategy or planner-memory
bound; those remain benchmark questions.

Correct facts preserve rows against the corrected setting-off engine. Stale
no/profile facts can miss grants; stale yes or inherited positive choices can
lose fallback grants, never add rows. Odd occurrences and convergence inputs
retain the ordinary decision. Prepared facts can remain stale after writes,
expiry or rollback under their existing rules. More questions and statement
variants can offset smaller data SQL. Neither a larger ideal-policy result nor
caller negation of an entire ORM scope is covered by this subset contract.

#### Kept statements and the policy fence

A statement is compiled once and kept as Django's SQL with placeholders.
Its body and ordered id-set definitions are frozen SQL and parameter tuples,
not retained Django query graphs. Embedding binds parameters and registers
these definitions without asking Django to render the kept statement again.
The process keeps statements, fixed-target probes, Boolean constants,
size-refusal descriptions and shared target definitions in one LRU under
`REBAC_KEPT_STATEMENT_BYTES`.
Each hit refreshes recency. Each insertion reads the current budget and
evicts the least recently used entries until the total fits. An entry
larger than the budget serves the current call without displacing smaller
entries. A reduced budget still applies on that attempt. Reset clears the
entries and their byte total.

Each entry is measured once when remembered. Python's `sys.getsizeof`
counts the key tuple and the retained template, including its SQL body,
definition names, SQL and template bytes, parameter tuples and values,
and scope descriptions. Objects shared within one template count once.
A Boolean or refusal has only a small fixed charge. Dispatch measurements
belong to the observer so they cannot grow an entry after insertion.
The budget excludes shared objects behind the key, model graphs, allocator
overhead and the other caches.

Two profiled readers may share a named field target's frozen id set and the
definitions registered while producing it, in first-use order. Its separate
key starts with the unprofiled statement shape. It distinguishes the target
relation or permission, model and identity column, row reference, bound,
normalized visits, depth and polarity state, projection and relevant pinned
choices. Intersect the reference profile with the original target reach,
including broad relation names. Keep the outer statement key unchanged.
Only the SQL and parameter templates travel between compilers. Each compiler
allocates names against its own tables, keeps earlier registrations in place
and binds its own reader and clock at execution. A name or operand mismatch
rejects the entire import before registration. Never rewrite a Django body.

Compile normally for caveated targets (even with no tuples), verdicts,
contexts, wildcard constraints, subject-set or correlated readers, and
any state the key cannot represent. Expanded witnesses and inline targets
have no named projection to import. Sizing retains its independent Django
trees for expression height and predicate discovery. Emission that needs a
delegated target's fixed predicate memo also builds it locally. A definition
supplies no permission decision. Every use still reads its live facts.

The assembled SQL text has its own 512-entry least-recently-used cache, keyed by
connection alias and vendor, body SQL, ordered definition names/SQL/materialization and
EXPLAIN options. Bound values are concatenated in definition order on every
compile and never retained by this cache.
django-cte renders the outer prefix from frozen bodies on a cache miss; no SQL
is parsed or rewritten. Compiler query identity and mutation state remain
Django's own.
The statement-template key includes the policy, operation and permission, actor shape, database
alias and vendor, depth limit, active relationship model and scope model, and inside an evaluator
scope the actor's grant profile (see [Actor grant profiles](#actor-grant-profiles)).
The policy revision identifies the schema in this key. The local store also
distinguishes loaded schema trees so reloading a revision after an identity
setting changes cannot reuse an old statement.
The scope key also distinguishes the row-scope mode, effective origin,
own-arm fold and positive inherited choices. After checking eligibility, every
keys-mode fallback uses the compiled mode's key, including its full reference
profile. A lowered scope keeps its own key. Neither carries fetched membership lists or per-row fact
verdicts. The
[reach mechanism](#constant-arms-in-reach) adds exactly
the sorted tuple of `(target_type, target_name, fixed_id, answer)` for all
discovered questions in the scoped permission's granting reach, unknowns
omitted. Fixed ids here are policy names, not fetched actor facts; known answers are included even
when a position guard leaves them unused. Exactly this map is handed to the
compiler, which consults no answer outside it. An empty map shares today's
template and cache entry. The mode stays out of `_Operation.shape` and
`unprofiled`; there are no site paths or actor-bearing SQL signatures in this
key. Per existing shape/profile, `q` questions permit at most `3^q` answer maps
in the same byte budget. The key preserves the chosen completeness;
guarded lowering still only narrows whatever the answers.
The actor shape includes its type and relation suffix, canonical identity
status, named id and authentication status. Actor id, application clock,
point resource id, a bounded read's candidate identities and manual-schema
revision are bound parameters. A
permission with constant arms has two more statements per shape: the
constant arms alone, and the policy without them (see
[Inline permission scopes](#inline-permission-scopes)).

Prepared policies have a separate 512-entry LRU per process. A statement that
carries caveat verdicts is compiled at each use. A policy with an override
deadline still ahead is prepared at each use; once its deadlines have passed it
is kept again.

Except on SQLite 3.54 and later, each distinct policy fence (database alias,
manual/stored revision and deadline interval) is one shared CTE within an owned
SELECT statement. Its references
stay inside the predicates they guard; a false annotation cannot disable an
unrelated OR arm. Fences have no actor-dependent id sets, so they remain shared
when different actors require separate nested id-set bindings. Different bound
manual revisions retain separate definitions. Unowned roots keep local
WITH definitions, and a kept predicate executed alone carries its own fence.
On SQLite 3.54 and later, every fence keeps the direct `SchemaGeneration` table
read, whatever the statement's size or id-set expansion. This also covers plain
roots, their aggregates and writes, whose scopes assemble separately: a small
fence-only scope following a wide scope cannot introduce a late fence CTE name.
The existing id-set expansion budget and refusal limits still apply.

Every statement carries the policy fence: it selects from the
`SchemaGeneration` row and requires the revision it was compiled for. A scope
predicate pins the revision when its policy is prepared. After a
policy change, a statement compiled for the earlier revision selects no rows
and a point check in flight answers `NO`; the next operation reads the new
policy. Every override deadline still ahead is part of the fence too: a scope
prepared before a deadline selects no rows once the statement's clock passes
it, until it is built again with the new composition. A recaveat chooses its
CEL expression by the application clock, so a statement prepared after its
deadline also requires the statement's clock to have passed it. A statement is
kept per fence: one prepared on the other side of a deadline is compiled
again. Before any policy is published the
fence matches nothing and reads are closed. A manual schema (`set_schema()`, `rebac.testing.install_schema()`)
has a digest of the schema as its revision, and the generation row must
exist.

#### Actor grant profiles

Inside an evaluator scope a statement is compiled for the stored grants its
actor can hold (proposal 0019). The actor's **profile** is the set of stored
relation keys `(resource_type, relation)` in which a relationship row names the
actor, a wildcard of the actor's type, or a stored subject set the actor is in,
subject sets followed to a fixed point over relationship rows. Expiry and
caveats are not read, so the profile is a superset of what the actor holds.

- **What is left out.** In a stored relation whose key is not in the profile,
  the allowed-subject groups that end at the actor are not compiled: the plain
  subject, and a subject set whose relation is stored and admits only plain
  subjects and other such sets. A wildcard, an arrow through the relation, and
  a subject set whose relation is backed compile as ever. The ordinary
  traversal folds the algebra, so a constant arm the actor cannot hold needs no
  witness.
- **Granting positions only.** Nothing is left out inside the operand of an
  exclusion, in the depth statement or in a recursion's convergence test: there
  a missing arm would admit instead of deny.
- **The planner's bound.** A constant arm may admit every row of its type, so
  PostgreSQL plans each id set of that type as large as the table and joins
  by hash. Where the profile folds such an arm in a statement that builds an
  id set, its place keeps `(SELECT FALSE)`: a condition that never holds,
  that PostgreSQL plans as a parameter it does not know, and whose false value
  gates the scan so nothing runs. Without it PostgreSQL trusts its estimate of
  the actor's own rows; where that is low, a broad read over 500,000 rows
  that embeds the scope twice scanned a 25,000-row id set once for each
  candidate row and did not finish in 30 seconds. The bound is emitted on
  PostgreSQL only, only where the full statement would compile the arm, and
  not in a witness statement or a check of the one object the arm names.
  **One bound sizes an id set.** The bound is false, and is kept where a
  false arm is dropped: once for a disjunction. A union of bounds is one
  bound, a bound beside another condition or less an exclusion is that bound,
  and a permission that compiles to bounds alone builds no id set of its own.
  A relation into such a permission (an arrow through a field, a stored
  relation or an attribute, or a subject set) is a bound of its own type,
  with no subquery over the target that selects nothing. Several constant arms
  an actor holds none of (the administrator's, a role
  held on every row, a role named through other permissions and narrowed by
  an exclusion) therefore cost what one costs.
- **When it is read.** One statement at the first compile for an actor and
  database in the scope. It is kept for the scope and read again after a
  library relationship write. It is not kept while the thread has written
  relationship rows in a transaction that is still open, because those rows may
  roll back: until that transaction ends it is read at each compile, and a
  queryset read compiles twice (its scope, then its statement). A later
  transaction, or one that writes no relationship row, keeps its profile. A
  call with an explicit consistency requirement reads it at that call.
- **What reading it costs.** The same however many rows name the actor. One
  statement reads at most 1,000 rows that name the actor or a wildcard of its
  type and at most 1,000 that name a subject set it is in, following a row as
  a subject set only where the schema allows one. Within both bounds the
  profile is exact. Past one, a second statement probes each relation name
  that can hold stored rows, once, on the `(subject, relation)` index, and the
  profile holds that relation on every resource type: wider, never narrower.
  An actor in more than 64 subject sets whose rows pass the bound has no
  profile. A consumer that writes a relationship per record gives its users
  as many rows as records; reading them all cost 240 ms for 100,000.
- **Freshness.** A revoked or expired grant is still compiled and evaluated
  live. An executed single point decision in `_point_result` reads its profile
  again after a miss, unless it already read it freshly; a profile that moved
  decides the check anew, at most once. `_check_chunk` does not perform this
  refresh, and a kept evaluator decision bypasses the backend. A read may be
  narrower, never wider, until the scope ends when a grant of a kind the actor
  did not hold is written by another process or behind the library; a check in
  the same scope refreshes the profile and reads are exact after it.
- **Who has one.** An actor that is a plain subject (no subject relation, not
  anonymous, a real id), however its grants reach it: directly, by wildcard
  or through stored subject sets. Every other actor's statements are compiled
  in full, as are every actor's outside an evaluator scope.
- **Kept statements.** A statement is kept per profile and shared by every
  actor with that profile. More distinct profiles can leave room for fewer
  permissions in the statement cache.

In keys mode a root or candidate scope can narrow a relation name that the
profile holds on every type. After eligibility and pinned choices, before
sizing, one batched statement tests the missing type and relation pairs
used for direct membership. It reuses the profile's subject condition,
including the sets already read. A negative answer permits the ordinary
profile omission rule. A positive answer still requires a live grant.
An absent profile leaves every kind unknown. Embedded scopes, compiler-built
predicates including fixed targets, and compiled fallbacks always use the
reference profile.

Pair answers live with the evaluator's profile for the same actor, policy
and database. A refresh or library relationship write discards them. During
uncommitted relationship writes each render asks afresh. A first grant of
a previously absent kind committed elsewhere after a probe can be missed
until refresh or unit end, before ordering and slicing. A single check still
tries the point decision after a candidate miss. Explicit consistency reads
skip that candidate attempt.

Only a lowered scope keys its template by the reference keys and broad
relation names in the permission's reach, plus the separate pair answers
used. An absent profile stays distinct from an empty one. After the live
eligibility checks a matching template can supply its size decision and arm
labels without rebuilding the predicates. No template supplies a grant.

`REBAC_ACTOR_PROFILES = False` compiles every statement without a profile.

#### Switchable read mechanisms

Experimental, [proposal 0020](./proposals/0020-switchable-read-mechanisms.md). Each is a setting that is off by
default and changes no statement while it is off. They exist so that a consumer can turn one on, compare cost and
results on its own reads (`rebac.testing.compare_mechanisms`, the [policy benchmark](#the-policy-benchmark)) and
decide. The existing mechanisms retain their result contracts and the limits below, falling back where they
cannot handle a policy. Reach has a different contract: correct current answers on unchanged data preserve
results, while stale answers may narrow a read, never widen it. No folds a granting arrow; a qualifying yes
selects one live union arm under the equality guards above.

| Setting | What it does | What keeps the compiled statement |
|---|---|---|
| `REBAC_CONSTANT_ARM_REACH` | Fixed-target no answers fold granting constant arrows; qualifying yes answers select a live union arm; see [Constant arms in reach](#constant-arms-in-reach) | Unknown answers, every negated context (double subtraction included), upper bounds, bare references and deferred surfaces; yes also requires the path, TRUE, source-deadline and inherited-choice guards above |
| `REBAC_EVEN_EXCLUSION_FACTS` | Existing profile and reach facts also apply at lower-bound occurrences under exclusions | UPPER occurrences, convergence inputs, unknown facts, deferred surfaces and every existing yes-selection guard |
| `REBAC_CHECK_ROW_SCOPE` | A concrete single check with inherited/reach advice first executes the existing model-row scope for its candidate | Own positive answers immediately; ineligible calls and no-advice cases retain the point path; every scope miss recovers through it |
| `REBAC_STRUCTURAL_PREFETCH` | A prefetch's children are read by the foreign key that names their parents, with no permission statement, where the child's action is a union with the arm `relation->parent_action` over that unfiltered foreign key (`rebac.structural`) | An intersection or exclusion above the arm, a filtered or generic backing, an edge inside a recursion, another database than the parents', an override of any kind |
| `REBAC_EVALUATOR_SCOPE_REUSE` | The existing bounded evaluator caches also retain decisions about live-backed types and inside transactions; context-free `held`/`held_many` share the admission/field cache | No evaluator scope, expiring relations, any caveat in the schema, unusable policy generation, a connection awaiting rollback, reporting a database error or closed in a transaction; ordinary size bounds and explicit-freshness exclusions still apply |
| `REBAC_ROW_SCOPE` (`True`, `"always"`, `"named"`) | Correlated `EXISTS` conditions test grants on the row's id, a parent satisfying its own conditions or a constant's fixed object (`rebac.rowscope`). | Recursion, a caveated or expiring relation, a backing the walk does not read, more than 24 subqueries, or an embedded, combined, counted or aggregated queryset. |
| `REBAC_ROW_SCOPE = "keys"` | Classify scopes by [purpose](./proposals/0030-row-scope-through-keys.md#which-scopes-are-lowered) before consulting the statement cache. | Lower positive stored relations, up to two consecutive subject sets, enforced forward keys, actor columns and constants on integer identities. Roots, bounded candidates and embedded reads use the compiler's reference profile. Projections, enumeration, joined-row and field gates, all write admissions and unclassified internal calls are never eligible. |
| `REBAC_BOUNDED_WALK` | `held` and `held_many` read the permission from the candidate rows by one lookup per relation (`rebac.walk`) | A recursive or caveated part is asked of the compiled statement alone; candidates that name no row keep their compiled answer |
| `REBAC_DISPLAY_FIELDS` | A joined row, or a caller-supplied to-one `Prefetch` level's row the actor may not read, is delivered with its key and declared display fields, the rest hidden as a denied field is (`rebac.display`) | A model that declares no display fields |
| `REBAC_TRUSTED_IDS` | The id conversion is the cast alone (`rebac.codec`) | Text and UUID identities |

- **Live keys (proposed).** [Proposal 0030](./proposals/0030-row-scope-through-keys.md#which-scopes-are-lowered)
  preserves the compiled scope's pinned choices. Public `scoped()`,
  `scoped_for_aggregate()` and `LocalBackend.queryset_filter()` supply
  `embedded`. Library callers pass their own origin privately. Public
  `held` and `held_many` and the first candidate of a read check use
  `candidates`. Joined-row loading, field gates and writes use `other`
  even through those same bounded helpers, including outside a model write.
  A candidate omission cannot supply a denial to these callers.
- **Omissions (proposed).** Only roots and candidates may refine the profile
  past its bound. They may also omit absent parent types under the
  [limits below](#known-limits). Embedded uses keep the reference profile
  and require exact parent choices because the caller may negate the scope.
  A nested ALL retains the selected arm's live witness and all guards.
  In keys mode an effective root proved false by either builder raises
  Django's `EmptyResultSet`. Fetches, counts, existence tests and aggregates
  with a known empty value send no data statement. Django still executes an
  aggregate whose empty value it cannot determine. Candidates, embedded
  operands and writes keep a local false condition.
- **Shared conditions.** On one row, a lowered positive union includes each
  condition once through same-type aliases. An intersection or a row-flag
  subtraction keeps its own operands. Distinct uses of a shared lookup
  reference one named id set, including a path's source rows. Two field
  arms can reach the same stored relation through different source models.
  When one arm delegates, match the compiler's projection before shortening
  its column name or simplifying a nested subject-set membership. Reuse a
  matching target even when the other arm was visited first. Each incoming
  link retains its own filters and existence checks. The size
  limits still charge a full copy at each reference. A remembered size
  refusal skips expansion only for the same lowering inputs and limits.
  The compiled template lookup still uses the full reference profile.
- **Generic keys (proposed).** Each lookup requires its target row on the
  statement's alias, even under ALL. For an indirect anchored end arm that
  target is the end alone. Without matching live readiness a fresh read
  follows the original pointers (`lowered:unanchored`) and needs no route
  agreement. Only the anchored form checks the physical routes.
  If indistinguishable routes disagree on end actions after applying the
  scope's pins, the whole permission stays compiled with `anchor-routes`.
- **Correlated row conditions need PostgreSQL's JIT off.** A statement of correlated subqueries is estimated expensive and
  the JIT compiles each one: a 40-subquery scope over three rows ran 6 s with `jit = on`. The library sets no
  database option.
- **The correlated form asks each row the caller's conditions select.** Where those select many rows and the actor
  holds few, the id set would have named the few: on 3.2 million rows of which the actor holds none, a page cost
  152 ms against 17 ms compiled. `"named"` confines it to queries that name their rows.
- **No delivery across an edge of a recursion.** A child whose permission, or a permission its union opens on the
  way to the arm, is in the recursive component of the arm's target reads the parent's permission one hop into
  the component, with one hop less of `REBAC_DEPTH_LIMIT` than the parent was admitted with: such children keep
  their statement. An arrow into a recursion from outside it is read with the whole limit and is delivered.
- **Admission is per database.** Children are delivered only when their queryset reads the database the parents
  were read from.
- **A delivery serves one evaluation.** Only the evaluation that reads the child rows inside the running prefetch
  is delivered. A count, an existence test, an aggregate, `iterator()`, `explain()`, an eager `scoped()` and an
  embedding carry their statement, inside the prefetch too, and the queryset keeps no delivered query: whatever it
  sends after the delivered evaluation, or after one that raised, is decided again. The record of admitted parents
  serves the thread, and the asyncio task in it, that runs the prefetch, until the prefetch ends: a context copied
  while it runs (a signal receiver's `contextvars.copy_context()`, a task or a thread started then) delivers and
  admits nothing, there or after. Django's async ORM runs a whole evaluation in one worker thread, and delivers.
- **A union's arms are read as the compiler reads them.** Structural prefetch and the walk open a permission named
  in a union into its own arms, and a built-in name there is the actor's state, never a permission declared under
  it (`rebac.schema.ast.is_builtin_reference`, `member`, which the compiler resolves names through).
- **`rebac.rowscope.explain(model, actor, action)`** says whether a permission is written as row conditions, with
  how many subqueries, and each obstacle by the relation it sits on.
  In `"keys"` mode it reports `prediction=True` for a fresh root or the
  supplied `origin=`. It checks the policy for the requested action
  without preparing a read or consulting pins.
  The [fallback decision](./proposals/0030-row-scope-through-keys.md#the-fallback-decision)
  examines the original reach, including unused arrow targets.
  The policy plan lists `obstacles` with their codes and policy keys.
  For `backing` it distinguishes `lineage`, `attribute`, an unsupported
  `key` and an `unresolved` declaration. Each entry in `delegations`
  identifies the rule containing a field arrow, its relation, its target
  and the target's complete obstacle list. Source filters belong to the
  incoming relation. A tag, either operand of an intersection and the
  excluded side of a subtraction prohibit delegation along that path.
  Stored and fixed arrows keep their wire identities.

  Plan supported row targets deepest first, treating each recursive
  component as a single boundary. An obstacle inside a planned target
  still matters on a second path that reaches it outside that target.
  `applies` and `blocked` describe the lowered reach. At each surviving
  cut the compiler supplies its ordinary lower-bound id set under the
  statement's single live gate. It uses the original visits, point
  reference, profile, pins and fold. The lookup sees neither observed
  parent types nor exact kinds. An inherited selection of the target
  itself keeps its live witness. A deeper selection keeps the target's
  projection inline when the compiler does. A generic arm shares the type
  guard across actions and needs no surrounding target select when every
  action already selects existing rows. These arms carry `kept:delegated`.
  `count_scopes()` includes the remaining policy codes in each compiled
  dispatch's `obstacles` field independently of that outcome.

  Every scope prepares the compiler's own fixed-target choices when
  reach is enabled, including on policy, origin and size refusals.
  Dropping a choice can reopen
  a sibling with a different reader binding and force the assembler to
  keep a local copy of every dependent definition at each use. The selected
  arm still rechecks its witness live. Equal bindings share the ordinary
  statement definitions, and incompatible bindings still stay local.

  At roots and for candidates, before asking exact-kind questions, check
  the policy and the operation's known restrictions. Charge unanswered
  kinds at their live cost. The ordinary compiled read includes the
  profile, own and inherited witnesses and any enabled reach batch.
  A PostgreSQL template consisting only of a false planning bound keeps
  that bound in compiled mode. A keys root can skip dispatch on the same
  proof, even when the other mode built the template.
  A point check skips the optional row attempt when the scope is ineligible.
  Answers already obtained for eligible reads can make a later scope fit.
  Lineage and a row's own attribute remain compiled. So do
  unenforced and non-identity single forward keys.
  The render also checks the database, actor,
  context, pinned choices and expanded size before template lookup. In both
  relationship layouts, `"keys"` permits up to 512 structural sub-selects
  and 16 levels below the scoped row on PostgreSQL and SQLite. Unmeasured
  vendors, including MySQL, keep 24 sub-selects and 8 levels. Count each
  inline copy. The bind limit is
  32,766 or the connection's lower limit, including padded candidate slots.
  A delegated reference costs one lookup and one level. A separate
  physical bound includes its complete definitions. Use one disposable
  reference compiler per description, shared across pruning attempts.
  Count actual parameters, including every repeated path of a JSON
  transform. Include each named definition once and, on backends that
  count copies, every in-place occurrence through the definition graph,
  including a second binding. Apply the assembler's 8,000 cursor ceiling
  there. Record nesting after placement without imposing a limit on it.
  Record the scope's SQLite expression height and the largest number of
  terms in any one compound SELECT on every vendor. On SQLite check both
  against the current Django connection's `SQLITE_LIMIT_EXPR_DEPTH` and
  `SQLITE_LIMIT_COMPOUND_SELECT`, including on template reuse.
  A leaf has height one. Each operator adds one to its tallest operand.
  Fold AND and OR from the left in Django's order. IN and EXISTS include
  the highest expression of their SELECT. During name resolution SQLite
  adds the height of each enclosing expression again. Bound the largest
  such sum, including the fence and scope membership. A definition reached
  through FROM is resolved at that level in either placement. Compound
  branches contribute their maximum height and are counted together only
  within their own compound. The caller's filters and any further enclosing
  queries still face the database's limits independently.
  Reject an unbounded expansion or an excess as `size` before
  registration. The existing statement cache
  remembers the refusal under the lowered inputs and limits, including
  for a profile with broad names. A changed observation can make it fit.
  The compiler emits a single-use lookup inline and names a repeated one.
  Compatible direct arms of a union share the same lookup as in a compiled
  scope. Inline membership projects the guarded identity once. A match
  returns its non-null reference and a false or unknown comparison returns
  NULL, so testing the result for presence is two-valued under negation.
  A forward key to a stored relation compares the local column directly
  with those projected ids. Another forward hop selects the intermediate
  rows by their keys. Local filters stay on the declaring row. A column
  naming the actor compares the bound native id only for a canonical
  subject of the declared type. Reverse, multi-hop and many-to-many paths
  and filters crossing a to-many relation use a separate source subquery
  per arm. Both ends need integer primary keys. One join constrains the
  filters and the target together, leaving the selecting query unchanged.
  The target is the exact native actor operand or the ids of matching
  target rows. Repeated target sets are named once.
  A generic pointer requires integer primary keys on the source and every
  declared target. On the statement's database each arm checks its source
  filters and the content type by natural key, then looks up the object id
  among the target's own rows. This checks existence once at every hop,
  even for a permission held on all rows. A positive union asks the same
  pointer and type with the same filters for all its actions in one select.
  An intersection keeps its own arms. Literal type constraints and candidate
  type choices narrow the granting arms only at the original root reference.
  At roots and in candidate reads inside an evaluator scope, a generic
  arm can also be omitted when its **column** holds no row of that type.
  A literal or candidate type choice at the original reference takes
  precedence there. A traversal below that row can use the column fact
  independently. Embedded scopes keep every declared type even in an
  isolated snapshot. Compiler-built predicates, including fixed targets,
  never receive column observations.

  One lazy statement per database, concrete owning model, type field and
  policy reads the natural keys of the declared types present, across all
  permissions and readers. With a leading index it asks one existence
  question per type in the same statement. Otherwise it reads distinct
  natural keys. No database-local content-type id is retained. The lowered
  template key includes the applied sets by column. The size limits charge
  the surviving arms. The policy check still considers every declared arm.
  The `present-types` fact counter records each probe.

  The observation ends on evaluator invalidation or outermost scope exit.
  An isolated read snapshot has its own identity. Opening another snapshot
  cannot reuse the earlier proof. An owned insert, update or delete that
  can change a type field discards its observation regardless of evaluator
  reuse. Until the transaction ends reads keep the declared arms for that
  column. A write outside these owners, including raw SQL, an unowned bulk
  change or another process's commit, can first introduce a type between
  probe and use. Until invalidation or unit end this can lose qualifying
  rows before ordering and slicing, lower a count or omit a held id.
  A slice can show the next row. Applications must keep unobserved writes
  out of the probe-to-use interval in the same transaction.

  A direct actor comparison also checks type, canonical identity and existence.
  A direct constant compares the fixed
  object with that subject. A fixed arrow rechecks its target live,
  including an audience derived from a subject attribute. A nested
  all-row condition still needs the link, its filters and its live witness.
  A subtraction may exclude a [row flag](./proposals/0030-row-scope-through-keys.md#the-forms)
  on the declaring model's own row when its resource identity is unique
  and non-null. With a false built-in target the left operand stands.
  Otherwise the live filter excludes only on a true match. SQL unknown
  does not exclude, an explicit matching `isnull` does, and JSON null at
  a key keeps its usual meaning. The bind budget includes every parameter
  Django emits for the filter on the statement's database.
  The builder uses the scope compiler's pinned choices. An inherited
  selection rechecks the selected permission's constant arms alone, with
  the incoming link and its guards intact. A negative reach answer folds
  just its arrow and retains PostgreSQL's planner bound. A positive
  answer that qualifies for union selection leaves only that live arm.
  The expanded limits include these rechecks at every use.
  Each statement reads its grants, links and nested memberships live.
- **`rebac.snapshot.read_snapshot()`** opens or joins one transaction for a unit of reading in which the library
  keeps decisions; a relationship write through the library inside it ends its standing. The isolation level is
  the application's to configure.
- **A fence, as on a compiled statement.** The walk's lookups and the row conditions admit nothing while the
  published policy revision is not the one they were built for.
- **Nothing runs when nothing is enforced.** `REBAC_ENABLED = False` answers before any of them.
- **Several statements, several states.** A compiled answer is one statement. Structural prefetch and the walk
  read several, each seeing the state committed when it runs, so under READ COMMITTED a decision can be assembled
  from adjacent states. Inside one snapshot (a transaction on a connection configured for repeatable read; any
  transaction on SQLite) every statement reads the same data, but each reads its own instant, so a deadline (a
  row's expiry, a caveat that reads the time, an override's) can fall between two of them: a parent admitted, or
  an arm proved, just before it, is used by a statement that runs after it. After an exclusion the walk reads the
  fence again, so a policy revision published under it answers nothing.
- **Scope reuse is an explicit consistency choice.** `REBAC_EVALUATOR_SCOPE_REUSE = True`
  lets checks, context-free bounded checks, field visibility and guarded joined-row
  admissions reuse eligible decisions while their evaluator scope is active,
  including live-backed policies and transactions. It adds no decision cache and
  retains the existing LRU bounds. `watch.model_write` ends reuse on successful
  exit from an owned backing write, including auto-created M2M through saves,
  creates and deletes, owned queryset updates and owned bulk operations. Explicit
  listeners cover only backing models from already validated policy generations,
  for saves/deletes/M2M changes outside that owner and collector cascades; they
  never query policy revisions or listen to library-internal tables. The existing
  process-wide generation invalidates transitive dependants and suspended scopes.
  Library relationship writes still invalidate through that same generation.
  Unowned `QuerySet.update()`/`bulk_update()` and `bulk_create()` (including
  upserts), and database-level `DB_CASCADE`/`DB_SET_NULL`/`DB_SET_DEFAULT` changes
  whose deleted parent is not itself watched, can remain stale until `invalidate()`
  or scope exit. Python collector cascades/SET updates are covered by the watched
  backing path or collected model. External commits without an in-process
  invalidation have the same staleness bound. An older grant can survive those
  unobserved writes. Keep scopes to one request or check run. Final exit clears
  the evaluator's caches; a copied context or task continuing after that exit uses
  default eligibility and cannot refill opt-in decisions. Reinstalling an explicit
  evaluator opens a new lifetime. Eligibility follows the evaluator storing the
  answer, not an unrelated ambient evaluator.
  The setting never caches queryset results: each scoped read still executes its
  statement. Its constant-arm witnesses also use this eligibility owner, so a kept
  negative can omit an arm and shrink later SQL; a positive is still checked in
  SQL. Expiring relations remain excluded. Caveated schemas keep default caching
  eligibility, without the live-backed or transaction extension.
- **Rollback ends transaction reuse.** Opt-in keys include each deciding connection,
  its atomic/savepoint stack and the identity of Django's commit-callback queue.
  Atomic release/rollback changes the stack; Django replaces the queue on any
  savepoint rollback (including manually created savepoints), transaction rollback,
  or completed atomic transaction. Strong identities prevent object-id reuse from
  reviving entries, including reentry of the same `atomic()` object without an
  intervening read. Manual savepoint release does not change Django's exposed state
  and may retain its committed decisions until the next boundary; a later rollback
  still ends reuse. Database-driver or raw-SQL transaction control is outside this
  contract: use Django's transaction APIs. No callback, transaction wrapper or
  database-specific SQL is installed to track the lifetime.
- **Display fields need a `RebacMixin` model**, whose `save` leaves hidden columns alone.

#### Observing row scopes

The query keeps its origin with its actor and database decision. A terminal
read prepares a `root`, including an ordinary multi-table child read.
Public `held` and `held_many` and the first attempt of a row-scope read
check prepare `candidates`. Eager application clones, nested and set operands
and application calls to `queryset_filter` prepare `embedded`. The library
passes the purpose explicitly through private calls, including the walk,
batching and evaluator reuse. Projections, enumeration, joined-row admission,
field gates, write selection, write admissions and unstated purposes prepare
`other`. A cached candidate miss must be decided again for these gates.
At render a subquery or set operand can only downgrade a root to embedded.
This includes an already evaluated queryset passed to a plain queryset's
`difference()`. Django compiles that operand on the outer connection
without setting its subquery flag. A write compiler or an open model
write on the alias forces `other`. These decisions
precede every template lookup, including hits.

`with rebac.testing.count_scopes(using="default", unit=None) as counts`
observes one connection. The read-only mappings `counts.dispatched`,
`counts.rendered_not_sent` and `counts.no_scope` count by
`(resource_type, action, origin, outcome)`. Each occurrence of a rendered
fragment in a dispatched statement claims one pending render. A discarded
branch or compile-only render stays unclaimed. A covered read
(`CONS.covered-read-scope`) reports `covered`; a positive own witness otherwise
reports `witness`. Other scopes report `compiled:origin` for `other`,
`compiled:mode` outside keys mode, and `lowered`, `lowered:unanchored` or
`compiled:<reason>` in keys mode. A surviving generic pointer at any
level of a lowered condition gives `lowered:unanchored` on builds and
kept hits alike. Structural delivery, correlated row conditions, a point
witness, a bounded walk, an evaluator hit and a point decision are counted
at their respective sites in `no_scope`. A root that raises `EmptyResultSet`
counts there as `empty`. Subject lookup uses point decisions.

`counts.statements` separately counts template `builds`, `hits`, `evictions`
and `oversized` attempts to keep an entry larger than the budget. A refusal
to keep an entry does not count as an eviction or change the read. The
`bytes` and `entries` figures show the whole process's current store,
including entries kept before counting started. They freeze at context exit.
`counts.definitions` counts shared target `builds`, successful `hits` and
`refused:<reason>` separately from whole-statement builds and hits.
While counting, `PermissionEvaluator.stats()`
also reports the three totals as `scope_dispatched`, `scope_rendered_not_sent`
and `scope_no_scope` and the template counts with a `statement_` prefix.
`counts.json_lines()` returns one line per dispatched scope containing the
caller-supplied unit, the SHA-256 digest of the statement text before binding,
resource type, action, origin, outcome and an `arms` list. Each line also
includes the whole statement's byte and parameter counts and the scope's
`size` record (see [Measuring scope sizes](#measuring-scope-sizes)). Lowered lookups
carry their policy kind and a label of `needed`, `kept:witness` for a
live constant target or `kept:unknown` when the profile could not decide
their absence. Empty roots have separate counts by unit, type, action and
origin without a statement digest. `counts.facts` counts each exact pair read by fact kind
(`kinds`) and a SHA-256 digest of its identity. The JSON lines append one
record per such digest with the unit, kind and count. No parameters or
actor ids are retained. Pending text is discarded on exit. Counting is opt-in.

#### A check asks the row scope first

Experimental, default-off `REBAC_CHECK_ROW_SCOPE`
([proposal 0028](./proposals/0028-check-row-scope-first.md)). In `compile/read.py::check`, after
the existing own witness is not positive, `_row_scope_yes` prepares the same `scope_expression`
as `_held`. Eligibility requires an evaluator scope, `context is None` (not `{}`), a stored resource
model and a canonical nonempty id, no explicit consistency (`fresh=False`) and no uncommitted
relationship writes. The last two exclusions run exactly the setting-off statements, with no new
operation or scope preparation. The existing backend enforcement-off return precedes all work.
A positive own witness has exactly its old statement sequence and skips scope preparation.

`scope_expression` remains the preparation owner. Its `_Scope` supplies inherited choices and known
reach answers. Advice requires an inherited choice or a known reach answer beyond the root's own
constant arms, enumerated by `Compiler.constant_arms`. An answer that only repeats the own witness
is not advice; profiles, an own-negative fold and even mode alone do not trigger an attempt. Reach
can be off when an inherited choice exists. `_row_verdicts`, shared with `_held`, executes the candidate
with the same CASE verdict, identity decoding and policy fence and yields native identities. A true
row with exactly the candidate's native identity returns through `_answer` as ordinary HAS, with
the helper's `operation.policy`. A different identity, false or no such row continues through the unchanged
`_point_result`, including profile refresh, generic type preparation, UPPER and depth diagnostics.
Only that ordinary path answers NO, CONDITIONAL or a depth error. A stale choice can cost extra
work but cannot be the reason an executed concrete single check denies.

The soundness contract is the existing tested implication from a model-row LOWER to a point LOWER
at that row's canonical id (`spec/test_read_surfaces.py`). `held`, `held_many`
and queryset writes already authorize this way. No point compiler receives new facts, and no
point statement key or decision cache changes. An unsupported identity raises `rebac.E014` on an
eligible check, as `held` does. With `REBAC_TRUSTED_IDS`, the row scope's trust in stored ids now also
reaches checks.

First calls can pay inherited/reach preparation plus the candidate statement; repeat calls can
reuse preparation. Denied calls additionally pay the entire ordinary point decision. Live-backed
targets need fresh reach probes.
Final-decision cache hits bypass preparation; their existing generation, alias and transaction rules
remain. Bulk, empty-id checks, subject lookup, `grants_all`, tuple-only enumeration, correlated
subjects and virtual preflight decisions keep their paths. A canonical id naming no row can pay the
attempt before falling back. The scope has live generic filters but lacks point content-type pruning,
so generic-heavy policies and non-integer identities need separate measurements. `rebac explain`
is unchanged. The benchmark includes labeled held/denied point cells with preparation and both
decision paths measured separately; the coordinator records its results.

#### The clock

The clock is the application's: `django.utils.timezone.now()`, read through
`rebac.clock.application_now()`, never the database's. Parametric permission
embeddings share one instant per outermost hooked SELECT, sampled when that
statement starts compiling and shared by every embedded permission and by nested
definitions for a different actor binding, so a fact that appears under both
polarities is read at one instant. Internal probes execute at their own
statement boundary with their own clock. An unhooked plain root retains one
clock per embedded scope; `share_id_sets()` opts that root into the common
boundary. Tuple expiry and override deadlines compare with that compile-start
instant when the statement runs. Compile-time probes and other work before
execution can therefore delay the comparison; nothing is re-evaluated when time
passes.

Enumeration's non-parametric branches are an exception: their compiler captures
the predicate's instant when the branch is built, while the policy fence samples
its instant during SQL compilation. The later fence check is conservative for
policy deadlines. Model-backed enumeration without caveat context uses the
parametric scope path instead. Neither path refreshes an already bound predicate
just because time passes.

#### Schema admission

`parse_zed` retains 0.42.3's identifier acceptance. Invalid syntax and reserved
words already refused still raise `rebac.schema.ParseError`. One shared
identifier-rule owner diagnoses declarations and references against the pinned
SpiceDB grammar through `rebac.W023`, including installed sources and stored
policy. `rebac check`, `rebac sync --check` and `rebac build-zed` surface this warning too, including through `call_command`.
Each diagnostic names the identifier and the broken rule and states that SpiceDB
export will refuse it. Rename policy names and stored relationship references
with an explicit migration before a future version refuses them. See
[the naming rules](./ZED.md#schema-language-quick-reference).

Every allowed subject type must be declared in the effective schema. App
fragments may refer to definitions in other apps; after assembly, `rebac sync`,
`rebac check` and `rebac build-zed` refuse unresolved types. Public
`validate_schema(schema)` validates an effective schema; fragment consumers
can pass `allow_undefined_types=True` and validate again after assembly.
Validation also
refuses wildcard-bearing relations included through another subject set, with
SpiceDB's exemption for references between relations of the same type, and arrows whose left-hand relation
admits a wildcard. Use an arrow to a wildcard-bearing relation instead of a
subject-set inclusion. The source system check reports these as `rebac.E029`.
Relations named `anonymous` or `authenticated` collide with the engine's built-in
subject references and are refused by schema validation, runtime installation
and ORM writes. An already-stored collision remains loadable in 0.42.4 so runtime
permission checks retain their previous behavior, but startup reports E029.
Existing collisions do not disable compile validation of later ORM policy edits:
an edit must still compile and cannot introduce another built-in collision.
Delete or rename the colliding `SchemaRelation` rows and migrate their tuples,
or correct the sources and run `rebac sync --force-overwrite --yes` after reviewing
its scope: it overwrites admin-edited baseline rows and deletes every stale row
in the selected packages, including unmanaged relations and permissions. Plain
sync may preserve these rows and is not sufficient. `migrate-storage` defers
stored E029 so a simultaneous layout mismatch can be repaired first.
The shared `is_builtin_reference` predicate determines which relation names are reserved. Permission expressions may still use these
built-ins normally; a relation cannot redefine their meaning.

#### Recursion

A self foreign key to a nullable unique `to_field` still tests the row
itself, including when that column is NULL, before inheriting from its parents.
List and point reads agree both outside and inside an evaluator scope.

A node is recursive when it lies on a cycle of the policy's dependency graph
that traverses a relationship: a self-arrow (`parent->read`), a nested group
(`relation member: auth/user | auth/group#member`), a role that includes
roles. Except for stored subject-set membership, recursion is bounded to
`REBAC_DEPTH_LIMIT` levels (default 8): the bound counts the relations
followed since the recursive component was entered, whichever of its
permissions they pass through. Recursive shapes lower to recursive common
table expressions built with `django-cte` where the columns allow it: a
finite CTE that carries its depth for a lower-bound path or tuple closure, and
a fixed-point CTE for stored subject sets. The CTEs are Django querysets; no
SQL is written by hand.
On MySQL (excluding MariaDB), their construction owner adds the optimizer hint
`/*+ SET_VAR(cte_max_recursion_depth = 4294967295) */` to the compiled SELECT.
This statement-local cap permits the library's fixed-point and depth-column
termination rules to decide when recursion ends; it changes no session or server
setting. PostgreSQL and SQLite keep byte-identical SQL.

A cycle of permissions that refer to each other at the same object, without
an arrow or a subject set, is not recursion in this sense. It is resolved
from the schema as its least fixed point and consumes no depth.

An arrow over a lineage relation (`lineage->base`) is not recursion either:
its targets are a row and all its ancestors at once, read from the path
column, so the statement has no chain to unroll and no depth bound
([Lineage-backed relations](#lineage-backed-relations)). Where a tree
maintains a path column, a lineage relation is the bound-free alternative to
`p = base + parent->p`.

| Recursive shape | Statement | Upper bound adds |
|---|---|---|
| A component made only of stored subject-set relations (nested groups, including several types) | One recursive CTE carries type, id and relation, starts from direct membership and membership in subject sets outside the component, and follows containment to a fixed point. Multiple internal edges are allowed. | Nothing: the component's closure is exact, data cycles included, independently of `REBAC_DEPTH_LIMIT`. |
| `p = base + parent->p` over a self foreign key | The row inherits when it, or one of its nearest `REBAC_DEPTH_LIMIT` ancestors, holds `base`: a chain of joins on the parent column, with `base` tested once against all of them. Arrows of `base` to a like-named permission of another type (`drive->read`) are not recursive arms. | The row has more than `REBAC_DEPTH_LIMIT` ancestors. |
| `p = base + parent->p` over another backed path to the same model (reverse, many-to-many, filtered) | The rows that hold `base`, then the rows whose path reaches the level below. | One more hop reaches a row outside the closure. |
| `p = base + parent->p` over a stored relation | The resources of the edges whose subject holds `base`, then the resources of the edges above them. | One more hop reaches an object outside the closure. |
| Any other shape (a cycle through several types, a recursive arm that carries an override) | The body nested in itself. | Every object reached past the bound. |

The contract:

- **A lower bound holds only what is provable within the bound.** For
  recursive paths other than stored subject sets, a queryset scope and
  `accessible()` include a row only when a chain of at most
  `REBAC_DEPTH_LIMIT` hops grants it. They never raise for depth. Stored
  subject-set membership is exact.
- **A point check never answers by truncation.** When the lower bound does
  not hold and the upper bound holds only because the bound was reached, the
  check raises `PermissionDepthExceeded`. It never answers `NO` for a chain
  it did not follow to its end, and never `HAS`.
- **A closure that converges is exact.** For the bounded closure shapes, when
  one more hop reaches nothing new the closure is complete, data cycles
  included, and the upper bound equals the lower one: the check answers
  `HAS` or `NO`.
- **A self foreign key has no convergence test.** A row with more than
  `REBAC_DEPTH_LIMIT` ancestors, which includes every row on a cycle of the
  parent column, is granted when an ancestor within the bound holds `base`;
  otherwise a point check on it raises.
- **Permissions that recurse through each other have none either.**
  `folder#view = viewer + project->access` with `project#access = member +
  folder->view` is the nested shape. Over a data cycle a check that is not
  granted within the bound raises instead of answering `NO`
  (`spec/test_divergences.py::test_d2_data_cycles` observes this refusal).

A recursive component is refused in two cases:

1. a permission of the component is reached through the right-hand side of
   `-` inside the component: `read = viewer - parent->read`, `read = viewer -
   read`;
2. one expression uses permissions of the component more than once:
   `read = parent->read + parent->read`, or two arrows that both lead back
   into the component.

Intersecting a recursive permission with something outside the component, or
excluding something outside it, is accepted: `read = (viewer + parent->read)
- banned` and `read = parent->read & member` compile. A `tighten` override on
a recursive permission is therefore accepted. A `disable` or `extend`
override that puts the recursive arrow on an excluded side is refused when it
is written.

A refused component raises `SchemaError`, whose message ends with
`(rebac.E016)`: when a permission is evaluated, and at the exit of the policy
write that would publish it (see [Writes](#writes)), so a policy written
through the owners never holds one. `rebac.E016` reports it as a system
check. Schema sync and storage copying defer the stored E016 diagnostic so their
repair commands can run; sync still validates the policy it publishes.
`rebac.compile.program.program_errors(schema)` returns the same
diagnosis for a parsed schema.

Where recursion falls back to nested SQL, statement size grows linearly with
`REBAC_DEPTH_LIMIT`. Measured on the scope
statement of the test schema's recursive folder permission, on SQLite:

| Shape | SQL per level | Limit at which SQLite refuses the statement |
|---|---|---|
| Stored relation | 2.5 KB | 21 |
| Filtered backed path | 3.6 KB | 19 |
| Self foreign key | under 0.1 KB | none up to 32 |

SQLite refuses with `Expression tree is too large (maximum depth 1000)`. The
figures are measurements of one schema, not bounds.

#### Caveats

A backed relation carries no caveat, so conditions exist only on tuples. A
statement cannot evaluate CEL. When a caveated relation is in reach of the
permission being evaluated, through references, arrows and subject sets, the
operation reads the distinct caveat instances of those relations in one
query: name, pinned context and `caveat_key`. For a fixed actor, a compiled
upper bound first excludes direct rows for other actors and subject-set or
arrow targets that cannot contain that actor. A correlated actor column needs
all candidate instances. It decides each remaining instance in
Python against the pinned and the supplied context, and binds the decided
keys into the statement. Large key sets use one delimited text value and
Django's string-position expression, avoiding a SQL parameter per key:

- a tuple is in a **lower** bound when it has no caveat or its key was
  decided true;
- a tuple is in an **upper** bound unless its key was decided false.

A tuple written after the preparation, with a key that was not decided,
counts in an upper bound only. There is no cap on the number of distinct
instances. A permission with no caveated relation in reach runs no such
query.

`caveat_key` is a digest of the caveat name and the pinned context, written
with the tuple by every supported write path: instance saves, raw fixture
saves, `write_relationships()` and `bulk_create()`. Reads use the stored key
with the stored context and never recompute it, because a database can
render a stored JSON number differently from the text that was written.

Sets decide caveats as point checks do, so `accessible(context=…)` agrees
with `check_access(context=…)`. Enumeration and scopes return definite
results only. A queryset scope has no request context: a tuple whose caveat
needs one is not in its lower bound.

#### Operations

| Operation | Implementation |
|---|---|
| `check_access()` | Inside an evaluator scope, a permission with constant arms is first answered by the constant-arm witness, decided at that check: `HAS` when the actor holds one; otherwise an eligible `REBAC_CHECK_ROW_SCOPE` attempt may answer HAS, and a miss follows the ordinary bounds below with every arm (see [A check asks the row scope first](#a-check-asks-the-row-scope-first)). The ordinary lower bound at the resource id, selected from the fenced generation row, can answer `HAS`. When it does not hold and neither a caveat nor a recursion is in reach, the answer is `NO`. Otherwise the upper bound is a second statement: when it fails, `NO`. Otherwise, when a recursion is in reach, a third statement probes whether the uncertainty is depth, and the residual evaluator names what is undecided. When the permission reaches relations of the resource's type backed by a `GenericForeignKey`, the row's content types in those columns are read first, by one statement, and the statements compile only the arms of those types (an edge to a party compiles `party->read`, not every target type's chain); each statement re-reads the content types, so a row changed in between selects nothing. `check_bulk_permissions()` reads them for a chunk by one statement per resource type, `lookup_subjects()` once for all candidate subjects. `accessible()` uses set queries over its universe branches; it does not check ids one by one. |
| `check_bulk_permissions()` | The answers of `check_access()`, with the work shared: see [Bulk checks](#bulk-checks). |
| Queryset scope (`queryset_filter()`) | `Model.filter(holds(key, At(type, identity column, identity field, row=True), LOWER))`, with every arrow and subject set inline. |
| `accessible()` | The lower bound over each part of the type's universe: the model's rows, the ids that tuples name at either end, constant targets, attribute containers, and field-backed targets whose model stores no rows. Wildcard and empty ids are excluded and the result is deduplicated. |
| `lookup_subjects()` | Concrete subjects and subject sets are `SubjectRef` values. Wildcard classes are `WildcardSubject(subject_type=T, excluded=frozenset(...))`; the exclusions are concrete `SubjectRef` identities, and the class covers no subject-set actor. Candidate identities include both operands of exclusions and intersections; compiled lower-bound checks decide their membership. For qualified identities, the additional subject-lookup bound in the divergence list also applies. A fresh, unnamed concrete identity decides the rest of a wildcard class, never a check of `T:*` as an actor. Conditional members are omitted or excluded. Cost grows with the identities named on paths from this resource; to ask about subjects already in hand, use `check_bulk_permissions()`. |
| Model-level check (empty resource id) | A row-independent grant, or any accessible identity of the type. |
| `grants_all()` | The lower bound at the empty id: only a row-independent arm can hold there. False for a permission with an exclusion on the row (in its expression or one it names on the same type): a row-specific fact can take it from one row. |
| Backed-edge write gate | `write` on the affected declaring rows. More than four ids that are rows of the type's model are tested by one scoped statement per 500 ids; the others by the lower bound, one by one. |
| Bulk write guard | Every resource id of the statement must be in `accessible()` for the action. Under an actor the statement holds only the rows the queryset's scope admits (see [CRUD enforcement matrix](#crud-enforcement-matrix)). |
| Field read gate `read__<field>` | `accessible()` for that permission. |
| `check_new()` | The walker over the candidate's proposed relations; an arrow into an existing object is answered by `check_access()`. |

The residual evaluator (`rebac.compile.evaluate`) never authorizes. It runs
only after SQL reported "lower bound false, upper bound true", reads the
tuples and columns on the paths of that one object, and reduces the
expression to the caveat instances and depth cuts that can still change the
answer. If a depth cut is among them the check raises
`PermissionDepthExceeded`; otherwise it returns
`CONDITIONAL_PERMISSION(missing=[...])` with the parameters still needed. The
set does not depend on the order of arms, rows or tuples. When nothing is
left undecided the answer is `NO`: a change observed between the statements
cannot become an allow.

Each residual has a hard budget of 100,000 nonterminal Boolean diagram nodes
and 200,000 distinct uncached Boolean reductions. Only new nodes and new
reductions consume these limits; row reads, graph visits, terminal operations
and cached reductions do not. Rows for other actors and unreachable subject-set
or arrow targets consume no diagram nodes. Compiled upper bounds remove those
targets together, without a statement per target. Each exact stored membership
component reads its actor-relevant edges in one compiled query and reuses those
rows throughout the residual, rather than rebuilding the closure at each group.
Conditions are reduced only
after their target contributes a nonzero residual. Membership, arrow targets
and subject enumeration have distinct row caches; enumeration remains unfiltered.
Exhaustion raises
`PermissionDepthExceeded`, in point checks, bulk checks and preflight hops
alike; it never becomes an allow or a guessed denial. This bound also applies
to intermediate diagrams in exact stored subject-set components with many
independent caveats. Data other users write on a reached path can enlarge those
diagrams and trigger the refusal; this is not a schema-only limit. It is
independent of `REBAC_DEPTH_LIMIT` and the read mechanism settings. Enumeration
still returns its compiled definite lower bound without running a residual.
The Boolean row helper used by Django auth and DRF catches this refusal and
returns `False`. `RebacPermission.has_object_permission` therefore denies;
an authenticated DRF detail request checked this way receives HTTP 403, not a
server error. A resource omitted earlier by queryset scoping receives HTTP 404.

Partial CEL contexts are evaluated before classifying a caveat as conditional.
For example, `a && b` with `a=false` denies, and `a || b` with `a=true` allows
without `b`. Missing names come only from the remaining undecided expression:
`(a && b) || c` with `a=false` needs `c`, not `b`. Pinned context still wins,
and a pinned or supplied `None` still means missing.
The evaluator uses cel-python's `Evaluator`, activation and macro internals;
the caveats extra requires `cel-python>=0.5,<0.6`. Version 0.4 can incorrectly
grant when a macro operand errors. The upper bound excludes
the next unverified minor release after 0.5.

A type whose model is unmanaged has no table the library reads without being
asked to: its objects are the ones that tuples, constants and backings name,
as for a type with no model. A backing that names a column of an unmanaged
model still reads it.

##### Bulk checks

`check_bulk_permissions()` shares one policy and the caveat verdicts
of items with the same actor, permission and context. Up to 50 lower-bound checks
are columns of one SQL statement over the generation row. The items that
remain undecided receive upper-bound and depth probes. A batch is split
when its SQL text exceeds about 64 KB; each predicate retains its actor
membership inline. Caveat alternatives on the same allowed subject shape share
one identity predicate and select their caveat names together; scalar registry
metadata lookups therefore do not repeat once per alternative. Residual
evaluation runs for each unresolved item.

#### Writes

A write changes the application's columns or the tuple table and nothing
else. The write gates keep the rules of the
[CRUD enforcement matrix](#crud-enforcement-matrix) and of invariant 5d
(a change to a backed edge requires `write` on every affected row of the
declaring type), with the same entry points: `save_base` and `delete` on the
mixins, the scoped and tracked querysets, the injected base manager, the
related-manager wrappers and the explicit-sender receivers.

- **The watch map.** `rebac.watch.watched_for(schema)` resolves, from model
  metadata alone, the models and columns that the schema's backings read:
  identities, backing paths, filters, through rows and inherited fields.
  `gate_policy(using)` returns the installed schema with its watch map, or
  `None` before a policy is published on the alias and while the library's
  tables are missing or incomplete during migrations; a write is then not
  gated as a backed edge, and reads are closed.
- **One transaction.** `rebac.watch.model_write(model=, using=, names=)` is
  the transaction an owned write runs in. It yields whether the installed
  policy reads a column the write can change.
- **Inserts** are authorized by `check_new` per candidate, including
  `proposed_relationships()`; a query over existing rows cannot authorize a
  row that is not there.
- **Stored values under a row lock.** A gate on a column the policy reads
  compares the stored value with the proposed one and checks `write` on the
  declaring rows of the old and the new edge. It reads the stored value with
  `SELECT … FOR UPDATE` when the database supports it and a transaction is
  open, which is the case in every owned write.
- **The key rule for queryset writes.** Under an actor, a queryset
  `update()` or `delete()` on a model with a resource type, and a queryset
  `update()` of a column the policy reads, select the primary keys of the
  statement's rows that the queryset's scope admits. A tracked queryset
  `delete()` on a model the policy reads selects those of all its rows. They
  gate exactly those rows (from their stored values when the write changes
  a column the policy reads) and write exactly those rows by key.
  A row that starts matching the caller's filter in between
  is neither gated nor written. A denied row denies the whole statement.
  `statement_keys(queryset)` exposes the same selection in ascending key order
  and `by_key(rows, keys)` yields each [batch of keys](#lineage-backed-relations)
  paired with the queryset restricted to that batch. Empty keys yield one
  empty batch paired with an empty queryset.
- **Tuple writes.** `write_relationships()` validates every tuple against
  the effective schema and saves the rows in one transaction; model save
  signals run for each row. `delete_relationships()` and queryset deletes on
  the relationship models delete in one transaction. Queryset `update()` on
  relationship rows raises `NotImplementedError`, because it can change a
  tuple's identity without a tuple write; use `delete_relationships()` and
  `write_relationships()`. `bulk_create()` with `update_conflicts=True` must
  target the tuple unique constraint and update only `caveat_context`,
  `expires_at` or `written_at_xid`; anything else raises `ValueError`.
- **Deleted objects.** When a resource or subject row is deleted, the
  explicit-sender `post_delete` receiver removes the tuples that name it at
  either end, so a reused identity does not inherit a grant.
- **Third-party models** listed in `REBAC_TRACKED_MODELS`, and the configured
  User and Group models, are gated on instance saves by an explicit-sender
  `pre_save` receiver, and on instance and queryset deletes by an
  explicit-sender `pre_delete` receiver (below). No owner collects such a
  delete, so the receiver gates it at the first row Django signals, inside
  Django's delete transaction and before any write: it collects the delete
  again from its origin and gates that collection as one batch, under the
  ambient actor, for what it changes and reaches. Each resource row the
  collector deletes with it is checked for `delete`, one check per model.
  The second collection applies only `CASCADE` and `DB_CASCADE`: a `SET()`
  callable or a callable default runs once, in Django's own collection.
  Their queryset `update()`, `bulk_create()` and `bulk_update()` are not
  gated: Django's own querysets write them. The library opens no transaction
  around their saves; the gate locks the row only when the caller is in one.
- **Models a value-writing `on_delete` points at.** Django applies
  `SET_NULL`, `SET_DEFAULT`, `SET()` and a custom handler to the dependants
  as an update, and the database applies `DB_SET_NULL` and `DB_SET_DEFAULT`,
  with no signal for the dependant rows. When the app registry is ready, the
  `pre_delete` receiver above is connected to every model that a foreign key
  with one of these `on_delete` points at, and to its proxies, whether or not
  the model is User, Group or in `REBAC_TRACKED_MODELS`: a `@rebac_subject`
  model no setting tracks included. No setting is needed. The models are read
  from the registry's foreign keys; the policy in force when the delete runs
  decides which columns are watched. Their deletes are gated as a
  third-party row's; their saves are not, unless the model is tracked.

**Backed-edge gates.** Every path below applies invariant 5d before the write,
under the actor named, and refuses the whole statement when one affected row
is denied. "Declaring rows" are the rows of every type whose backing reads
the changed column or through row, for the old and the new edge.

| Write | Owner | Actor | Checked before the write |
|---|---|---|---|
| `delete()` of a `RebacMixin` or `RebacTrackedMixin` instance or queryset, and a tracked base manager's `delete()` | `mixins.delete_collected`: Django's collector, collection forced for the rows a gate reads (`signals._GateCollector`, below), then `signals._gate_collection`, before `pre_delete` | the delete's: the instance's or queryset's pin, else ambient | declaring rows of every collected row (root, CASCADE rows, `DB_CASCADE` rows a gate reads, MTI parents, through rows), each for the columns of its own table, except resources the same delete removes; `delete` on collected resource rows as before, which a `RebacMixin` model's base manager skips |
| `SET_NULL`, `SET_DEFAULT` and `SET(...)` of a watched column, in a delete an owner collects | `_gate_collection`: the rows the update selects are read now and the update is frozen to them, so Django writes exactly those rows by key | the delete's | declaring rows, for the value the collector computed; an expression value is refused |
| `DB_SET_NULL` of a watched column | `_gate_collection` makes it a collector `SET_NULL`, written by the ORM before the parent row goes | the delete's | as `SET_NULL` |
| `DB_SET_DEFAULT` of a watched column | `_gate_collection` | — | refused while dependant rows exist: the database computes the value |
| `delete()` of a third-party row (User, Group, `REBAC_TRACKED_MODELS`) or of a model a value-writing `on_delete` points at (`signals._connect_value_targets`), and rows a collection no owner started reaches | explicit-sender `pre_delete`: at the first row Django signals, the delete is collected again from its origin, applying only `CASCADE` and `DB_CASCADE`, and gated as one batch (`signals._gate_unowned_row`); a row the batch does not hold is gated on its own | ambient | declaring rows of every collected row, except resources the same delete removes; `delete` on collected resource rows, one check per model; `SET_NULL`, `SET(value)`, `SET_DEFAULT` of a constant default and `DB_SET_NULL` of a watched column as that update; refused while `SET()` of a callable, `SET_DEFAULT` of a callable default, another handler or `DB_SET_DEFAULT` would change a watched column, or `DB_CASCADE` would remove a resource row, a watched row, or a row with such dependants |
| reverse FK and GenericRelation `add()`, `remove()`, `set()`, `clear()`, both `bulk` modes | the related manager, run with its instance's pin as the ambient actor and no ambient `sudo()`; the base manager's `update()` | the instance's pin, else ambient; never an instance's `sudo()` | the moved rows' own `write` and the declaring rows; a GenericForeignKey edge is not moved under an actor |
| base-manager `update()` of a watched column, foreign key or scalar | `TrackedQuerySet.update` | ambient | the rows' own `write` (resource models) and the declaring rows |
| base-manager `bulk_create()`, a `RebacMixin` model's included | `TrackedQuerySet.bulk_create` | ambient (a `RebacMixin` row's own pin) | declaring rows of each inserted row; an upsert whose `update_fields` name a watched column is refused unless bypassed; no `create` check |
| queryset `update()` assigning an expression to a watched column (a `Case`, `F()`, an annotation, a subquery) | `signals._gate_backed_update` | the statement's | the value the database computes for each row, read in a `SELECT` of the statement after its rows are locked; the `UPDATE` writes exactly those values (below) |
| M2M related manager `add()`, `remove()`, `set()`, `clear()`, from either side, a multi-table child or a symmetrical self-M2M (both mirror rows) | the related-manager wrapper, and `m2m_changed` for rows a consumer handler writes; the call runs with the instance's pin as the ambient actor and no ambient `sudo()` | the instance's pin, else ambient | `write` on the owner row and the declaring rows, by through pair |
| `bulk_create()`, `update()`, `delete()` through an auto-created through model's `objects` or `_base_manager` | `TrackedQuerySet` | ambient | as the related manager |
| `create()`, `save()`, `get_or_create()` and instance `delete()` of an auto-created through model | `save_base` and `delete` installed on the through model, which Django sends no signals for | ambient | as the related manager |
| tracked source instance `save()`, `bulk_create()`, `bulk_update()` | `RebacTrackedMixin.save_base`, `TrackedQuerySet` | ambient (a `RebacMixin` instance's own pin) | declaring rows |

An assigned expression on a watched column is decided on the database's
answer, not on a reading of the expression in Python. The owner reads the
statement's keyed rows under a row lock, selects each row's value with the
statement's own query (its filters, annotations and aliases), checks the
declaring rows for that value, and writes it as `Case(When(pk=…,
then=Value(…)))`, the shape of Django's `bulk_update()`, with the stored value
for any other row. Arm order, negation, `F("pk")`, a pk given as a string or
a `Value`, and type coercion therefore follow the database, and the `UPDATE`
evaluates nothing the gate did not decide on. A literal value is checked on
every keyed row without that `SELECT`. Django's refusal of joined references
in an update applies first.

The gates add statements to a write, and only to a write that changes what a
backing reads: the selection of the statement's keys, the stored values read
under a lock, one `SELECT` per key batch for an expression assigned to a
watched column, the declaring rows found by backing path, and one compiled
permission check per declaring type. A delete gates its collection as one
batch, whatever the number of rows. It collects the rows Django could
otherwise fast-delete or leave to a `DB_CASCADE` only where a gate or the
removal of a deleted subject's tuples reads them (`signals._GateCollector`):
rows of resource, subject and watched models, the through rows of an M2M
whose owner type has permissions when they are reached from the other side
(the owner row stays), and rows whose dependants' database `on_delete` a
gate reads. Django loads those rows and deletes them by key, 100 to a
statement. Any other row keeps Django's fast delete or `DB_CASCADE`. A delete
no owner collects is collected a second time, once, at its first row.

The collector's own writes and the consumer's `pre_delete` and
`post_delete` receivers of a delete an owner collects run as the delete's
actor, with no ambient `sudo()` in effect: a write such a receiver makes is
gated as that actor's.

A write to a proxy or a multi-table child is gated for the watched columns of
every table its rows span: a child that changes a column of its parent's
table changes the parent's edges. A delete removes the columns of each
collected row's own table: a child's `delete(keep_parents=True)` is gated for
the child's table, and a parent row a delete removes is collected and gated
as a row of its own.

**Policy writes.** The five policy models (definitions, relations,
permissions, caveats and overrides), `rebac sync` and
`rebac.schema_changes()` serialize on the `SchemaGeneration` row: the owner
locks it, creating it when absent, before it reads or writes policy rows.
Each write publishes a fresh revision. When the outermost owner exits, the
composed policy is validated once under that lock, so two changes that are
each valid cannot combine into a refused one; a refusal raises `SchemaError`
and rolls the transaction back. A policy that already failed to load or compile
when the owner started is being repaired and is not validated again. Existing
built-in collisions do not waive compilation or admit new collisions. Whether the
policy's backings resolve against the current models is a system check
(`rebac.E009`), not a condition of writing a row, so a stored policy can be
repaired while it disagrees with the models. The separate restriction-reach guard
always runs, even during such repairs: policy reach of restrictive overrides,
including expired rows, cannot disappear without confirmation (see SchemaOverride).
A refusal rolls back the owner's savepoint and leaves a caller's outer transaction
usable.
With manual autocommit disabled on SQLite, the caller must start a physical
transaction before calling the relationship writer.

**What a gate locks, and what it does not.** One gate takes a lock: the gate
on a column the policy reads locks the rows whose stored values it compares
(above). The write check itself reads the row and does not lock it. A write
that changes no column the policy reads therefore sends no locking statement,
and is not serialized with another transaction's change to the same row:
`save(update_fields=…)`, a `save()` of a row loaded with a hidden field (it
names only the changed columns), a queryset `update()`, `bulk_update()` and an
instance or queryset `delete()` can each run after another connection has
committed a change to what their check read, inside the caller's own
transaction as well. A full `save()` writes the policy's columns back and so
passes the locking gate. No gate locks the tuples or the other rows its
decision reads, and writers of different rows share no lock. A grant revoked
concurrently is not serialized with a write that was authorized before the
revocation committed. A delete no owner collects is gated on the rows it
collects again inside Django's delete transaction; Django collects an
instance delete before it opens that transaction, and writes the dependants
of a `SET_DEFAULT`, a `SET()` of a callable or another handler by the keys it
collected then, so a dependant that stopped referring to the deleted row in
between is written without a gate.

A rule that must hold against concurrent writers, such as "a published row
never changes", is the model's to enforce: lock the row before the check
(`select_for_update()` in the caller's transaction) or state it as a database
constraint. A permission cannot close that window. An application that needs
a stronger order uses a stronger transaction protocol of its own.

#### What a consumer must know

- **Ordinary scopes need no build step.** `migrate` and `rebac sync` suffice.
  Reads see the underlying rows after fixture loads, raw SQL, bulk writes
  and data migrations. Writes that bypass the owners escape their gates.
  Deployments using the proposed anchors must also follow the
  [withdrawal and verification procedure](./proposals/0030-row-scope-through-keys.md#verification-and-readiness).
- **Choose `REBAC_DEPTH_LIMIT` to cover the deepest recursive chain in the
  data.** A scope silently omits a row whose grant lies past the bound; a
  point check on it raises `PermissionDepthExceeded`. Raising the limit adds
  one level of SQL to every recursive statement.
- **An unresolvable backing fails the reads that reach it.** A field,
  attribute or const backing that does not resolve against the models raises
  `SchemaError` citing `rebac.E009` from every read whose permission reaches
  the relation. Permissions that do not reach it are still decided.
- **`rebac.E014`**: every identity that a statement compares with stored
  tuples needs an integer, text or UUID field without a custom conversion.
- **`rebac.E015`**: the models a permission reads must share the
  relationship database alias, because one statement joins them.
- **`rebac.E016`**: the shape of recursion (see [Recursion](#recursion)).
- **`rebac.E018`**: a model on a backing path needs a write owner
  (`RebacMixin`, `RebacTrackedMixin`, or an entry in `REBAC_TRACKED_MODELS`),
  so that writes to it are gated.

#### Known limits

- **Generic types on named rows.** If a candidate changes parent type after
  `held` or `held_many` reads the batch's types, an omitted positive arm can
  cost it a grant. The decision statement checks each retained arm live.
- **Parent types in a column (proposed `"keys"`).** The same limit extends
  to a unit's probe of a whole generic or anchor type column. Another
  transaction's first insertion of a type after that probe can leave rows
  out of root and candidate reads until invalidation or unit end. No extra
  row qualifies before ordering and slicing.
  A count, aggregate or `held` answer can be lower, and an ordered slice can
  include a different row. Embedded reads, explicit consistency or Zookie
  reads and reads inside writes keep all declared types unless a single
  isolated snapshot covers both probe and use. Discard observations predating
  that snapshot. The transaction sees its own writes. An [owned write](#writes)
  affecting the probed column discards the observation immediately, even
  with evaluator scope reuse off. Probe again or keep all declared arms.
  Consumers must prevent unobserved changes such as raw SQL or unowned
  bulk writes between probe and use in that transaction. Otherwise even an
  isolated snapshot can miss an inner row and widen a negated read.
  Write admissions always stay compiled. See
  [proposal 0030, Parent types present](./proposals/0030-row-scope-through-keys.md#parent-types-present).
- **Exact kinds past the profile bound (proposed `"keys"`).** Another
  transaction's first grant of a probed `(resource_type, relation)` after
  a negative answer may be visible to the compiled scope and missing from
  root and candidate reads until refresh or scope exit. This can only
  remove qualifying rows before ordering and slicing. The probe follows
  [profile freshness](#actor-grant-profiles), including invalidation after
  library relationship writes, a fresh probe at every compile while such
  writes are uncommitted and a fresh read for explicit consistency or a Zookie.
- **Trusted anchors (proposed `"keys"`).** Equality with the compiled scope
  requires the application to maintain the [physical walk invariant](./proposals/0030-row-scope-through-keys.md#a-physical-walk).
  A generic pointer alone does not cascade a deletion. If an intermediate
  row disappears and descendants retain a readable end, the anchored arm
  can admit rows the compiled walk denies. It checks the end row and trusts
  the intervening chain without a per-row join. Readiness cannot detect drift.
- **Empty-id stale reach denial (separate correction).** An unsaved-document check of
  `update = folder->edit`, where `folder#edit = (admin->member + editor)`, can miss an out-of-band
  administrator grant after a list pins admin reach no. The empty-id point misses the field arrow;
  `accessible_ids().exists()` can then deny using stale reach even after the profile refreshed.
  A reach-off ordinary enumeration can grant. Fixing this requires a recheck before NO or ordinary
  enumeration for this caller; `REBAC_CHECK_ROW_SCOPE` excludes empty-id checks.
- **Bulk stale profile denial (separate correction).** `_check_chunk` has no profile refresh/retry
  before NO. A kept profile can hide an out-of-band grant. The new check-row-scope switch does not
  change bulk checks. Kept final decisions have the separate out-of-band invalidation gap below.
- Recursive permissions lower to recursive CTEs where their columns allow it
  and otherwise expand into nested SQL to `REBAC_DEPTH_LIMIT`. Statement size
  and database planning work grow with the schema and bound.
- A queryset scope contains the permissions for its arrow targets and
  subject sets inline, each distinct id set once. A statement grows with the
  number of distinct id sets in its reach, not with the number of paths to
  them, and with the recursion bound. Inside an evaluator scope, inherited
  constant-arm witnesses can select inline target predicates containing only
  their constant recheck and live-row membership. These predicates
  vary with the positive witnessed-key set; other actors keep the ordinary
  statement. A read with no own witness pays one extra first-read statement
  per scope, shared by its inherited targets; it pays no repeat witness.
  For own witnesses, where the decision cache
  keeps nothing for the types the arms name (inside a transaction, or when a
  decision about them reads a model column), an actor who holds a constant arm
  pays one witness per read, other actors one per request, and their
  statements keep the constant arms' union branch. There is no scale claim.
- Within one evaluator scope, after a write that does not go through this
  process's tuple writes (raw SQL, a data migration, another process), one
  actor's operations can disagree until the scope ends. Scoped reads,
  `held()`, `held_many()` and the model rows of `accessible()` follow the kept
  constant-arm answer; `check_access()` decides the witness at the check, and
  `check_bulk_permissions()` and `lookup_subjects()` evaluate every arm. A
  granted constant arm is then seen by a check and not by a read; after a
  revoked own constant arm, the read of an actor who held it admits nothing,
  while a check still admits what the actor's other arms grant. Inherited
  positive witnesses follow the same denial-only contract: revocation can
  suppress other grants reached through that target until the scope ends.
  A fresh scope sees those other grants again. The read is narrower, never
  wider. Inherited positives also survive a tuple write through the library,
  including for fresh querysets in the same scope: a fresh child read may
  return `[]` despite other target grants. An own-witness read of that target
  first refreshes the shared answer and can make a later child read admit
  those grants. This order dependence ends with the evaluator scope; it is
  not limited to already prepared querysets or out-of-band writers.
- With `REBAC_CONSTANT_ARM_REACH`, a pinned no can miss a grant made after
  preparation, including one exposed by expiry of an exclusion in the target.
  A stale yes can lose sibling grants after revocation or expiry, until the scope ends or a fresh preparation.
  Reach answers are reusable across uncovered transactions and tuple expiry;
  fresh preparations re-probe after library writes, while writes outside the
  library may leave remembered answers until explicit freshness or a new
  evaluator scope. Live-backed targets are always re-probed. Existing prepared
  maps never change at render. These choices only narrow a read. Extra probe
  statements and answer-map variants can offset smaller data statements;
  probe templates share the statement byte budget. A positive own witness skips
  reach preparation and pays the switch-off cost, or less when an earlier
  read's reach answer supplies it. Positive inherited choices remove questions
  confined to their omitted fallback arms; an empty result pins no answers
  and costs no reach batch. Questions inside retained constant targets can
  still cost a batch unless equivalent current witnesses supply them. Pruned
  questions are not probed or remembered by that read; a later read that needs
  one pays its own probe unless another current answer supplies it. A
  non-positive own witness with no positive inherited choice still pays for
  pending questions after the own/inherited batch. Ineligible yes
  arms retain their unions and may pay for no reduction. See proposal 0026
  for supplied composed-policy measurements and the remaining scale limits.
- Yes selection never opens source-tagged alias references or recursive aliases.
  It leaves every negated context alone, including an even number of exclusions
  where selection would be sound. The TRUE proof still compiles the whole union,
  so selection does not reduce compile time. The library benchmark has no actor
  whose yes is not also an own witness, so it shows no change for this rule.
- **Kept final decisions after out-of-band writes (separate correction).** A cached check can be
  wider or narrower than the database. `PermissionEvaluator.check()`
  (also behind `check_field_access()`, and what GraphQL resolvers reach through
  the adapter's evaluator) and the field-visibility memo keep their answers for
  the scope under the decision-cache key, and only this process's tuple writes
  change that key. After a revocation written another way (another worker, raw
  SQL, a data migration), a cached answer keeps granting until the scope ends,
  while `check_access()` and the reads already see the revocation. Long scopes (Celery tasks, subscriptions) are the most
  exposed; open one scope per unit of work, or call `invalidate()`. A type
  stays cacheable unless a decision about it reads a model column, so in an
  application whose user type has a model-backed relation, the types that
  admit users directly are cached too (since 0.31.5).
  A kept NO can likewise miss an out-of-band grant without invoking the
  single-check profile refresh. The scope-first attempt preserves this cache contract.
- Id sets are driven from the actor's grants, not bounded by the rows the
  selecting query reads: a read of one parent's children computes the set of
  parents the actor reads, by index from its grants, and then that parent's
  children by key.
- PostgreSQL 12 and later, and SQLite 3.35 and later, materialize a CTE that a
  statement references more than once: an id set shared by several arms is
  computed in full once per statement, and the planner does not push the
  selecting predicate into it.
- SQLite adds up the expression depth of every subquery nested in a WHERE
  clause while it resolves a statement, and refuses one deeper than
  `SQLITE_LIMIT_EXPR_DEPTH` (1000 by default). Nested id sets would make that
  sum grow with the square of an arrow chain's length. Each id set is a CTE
  of the statement (see [Inline permission scopes](#inline-permission-scopes)),
  whose body does not count toward the depth of the expression that selects
  from it: the depth grows with the chain's length,
  about fifteen levels a type for a type with seven arms. SQLite still expands
  every reference to a CTE while it resolves the statement, so its work grows
  with the number of paths through shared id sets even where the text does not.
  A recursive form that falls back to nested SQL still grows with
  `REBAC_DEPTH_LIMIT`; choose that limit for the policy and the vendor.
- SQLite 3.54 and later hold that limit against the cursors a statement has
  allocated when it resolves a reference to a CTE, and count a copy of the CTE
  at every reference. A statement that would reach it has its id sets written
  in place (see [Inline permission scopes](#inline-permission-scopes)): its
  text is about 3.5 times as long, it takes about twice as long, and the
  policy benchmark's process peaks at 430 MB where it peaked at 310 MB. These
  statements are still refused there (`VIEWs and/or subqueries nested too
  deep`), and read by an older SQLite and by PostgreSQL:
  - one that holds a recursive closure (a group whose members are groups, a
    folder under a folder) which SQLite resolves after the statement has
    allocated 1,000 cursors: a recursive CTE keeps its name. A wide policy
    with such a relation is refused as before;
  - one that unfolds past 8,000 cursors or 2,000,000 characters. A policy
    whose paths double at each level gets there alone; so does an ordinary wide
    policy read for three or four actors in one statement, since each
    actor's scope is written out in full;
  - one that also names a CTE of the application's, where SQLite resolves that
    name after 1,000 cursors: the subqueries written in place count there;
  - several scopes embedded in a root that does not share id sets (a plain
    Django root without `share_id_sets()`, a write), which are each counted
    alone and can pass the limit together when a later scope retains an id-set
    CTE name. Fences read the generation table directly and add no CTE name;
  - one that reads a model backed by a database view at many places: the
    count sees the view as one table.

  A statement written in place binds a set's values once for each place it is
  written, and SQLite refuses one that binds more than the connection takes
  (`too many SQL variables`, 32,766 by default). A bulk check cuts its
  statements by their text, so it sends one statement for each item whose
  statement is written in place. It also gathers items that each read alone
  into one statement, and that statement is refused when the items hold a
  recursive closure and together pass 1,000 cursors. Run such a policy on
  PostgreSQL, or on SQLite before 3.54.

- Query plans on PostgreSQL tables of tens of millions of rows have not been
  verified. A trial at that scale is in progress, and this document makes no
  claim about its result.
- Third-party tracked models are gated on instance saves and deletes; their
  queryset `update()`, `bulk_create()` and `bulk_update()` are not. An
  untracked model that a value-writing `on_delete` points at is gated on
  deletes only. A multi-table child's `delete(keep_parents=True)` that no
  owner collects is gated as a delete that removes its parent rows too: the
  receiver that gates it does not see `keep_parents`.
- A delete that no owner collects is not seen at all when it starts at a
  model with no `pre_delete` receiver (no write owner, not tracked, and no
  foreign key with a value-writing `on_delete` points at it) and its
  collection holds no row that has one: the rows its `DB_CASCADE` removes,
  and its M2M rows, pass no gate, and the rows `DB_CASCADE` removes get no
  identity cleanup. When a `CASCADE` collects a row that has a receiver
  (owned, tracked, or of such a model), that receiver gates the whole
  collection as a third-party delete is gated.
- A type that names its write permission anything but `write` refuses its
  backed-edge writes; there is no directive to name it.

### Schema introspection

Tooling that needs to answer "which relation or role reaches this permission?"
should read the effective schema through `backend().schema()` and use the
helpers in `rebac.schema`. The stable read-only surface of the declarations is
`Schema.definitions` and `Schema.get_definition(resource_type)` (which returns
`None` for an unknown type), `Definition.resource_type`, `Definition.relations`,
`Definition.permissions`, `Relation.name`, `Relation.allowed_subjects`,
`Relation.backing` and `Permission.name`. `Relation.has_backing(resource_id=None)`
reports whether a backing applies to that object. With no ID it includes a
fixed attribute backing, which applies only to its anchor when an ID is supplied.
`Permission.expression` and the `Perm*` expression nodes remain opaque.

`find_relation(definition, name)`
returns the named relation or `None` if absent. Likewise,
`find_permission(definition, name)` returns the named permission or `None`
if absent. `field_gated_actions(definition, verb)` returns a frozen set of
full permission names beginning with `<verb>__`, empty when none match.
`subject_allowed_by_relation(relation, subject, *, caveat_name=None)` tests
whether a declared alternative matches the `SubjectRef`, ignoring caveats
for `None` and requiring an exact name otherwise (`""` means uncaveated).

The stable dependency and reachability helpers in `rebac.schema` operate on
the effective schema. `permission_sources(schema, resource_type, permission)`
reports direct relations, arrows as `(via_relation,
target_permission)` pairs, built-in actor terms, and traversed same-definition
sub-permissions. `relation_dependencies(schema, resource_type, permission)`
returns the candidate's own relations, including arrow sources and the local
dependencies of ancestors-or-self arrow targets.
`permissions_reaching_relation(schema, resource_type, relation)` names the
permissions with that dependency. `permission_object_sources(schema,
resource_type, permission, *, object_type)` reports statically named objects
of that type in positive branches, as described in
[Schema source and projection APIs](#schema-source-and-projection-apis).

`rebac.schema.accessible_is_exact(schema)` reports the absence of
builtin-actor and caveat constructs; it does not add a recursion restriction or
certify that the policy compiles. `live_backed_resource_types(schema)` names
the resource types some permission decision of which reads a model column, the
types the decision cache keeps nothing about. A field- or attribute-backed
relation, or a constant with filters (tested on the object's row), reads one; a
relation or permission reads one when anything the compiler evaluates to decide
it does (`rebac.schema.graph`): a subject set's relation, an arrow's relation
and its target on each subject type, a constant's target. A subject admitted
directly is compared by its id, so a model-backed relation of the user type
makes live only the types whose policy follows an arrow or a subject set to it,
not every type that admits users.

Role convention tooling should use `rebac.roles.roles_reaching(...)`, passing a
`role_resource_type` such as `"storage/role"` or `"platform/role"` rather than
assuming a single namespace.

---

## `RebacMixin` — model-layer enforcement

The headline feature. By inclusion, every model operation is gated against the effective user.

### What gets installed

1. `objects = RebacManager.from_queryset(RebacQuerySet)()` replaces the default manager. A concrete model may override `objects` with a `RebacManager` subclass (`RebacManager.from_queryset(...)` keeps a custom queryset's methods, and under mypy's Django plugin its type; pyright sees the verbs `RebacManager` declares, typed on the model); any other default manager leaves the model's reads unscoped and `rebac.E024` reports it.
2. `_default_manager` points at it; the base manager is an **owning, unscoped** manager. When the model declares none, the metaclass injects `_rebac_base = TrackedManager()` and names it in `base_manager_name`, even when consumers declare their own `Meta`. A model that declares `Meta.base_manager_name` keeps its manager, and so does a model whose parent model declares one: every parent model is read in base order, not only the first as in Django's own fallback, so listing `RebacMixin` first does not discard a base manager declared by an abstract parent. `base_manager_name = "_rebac_base"` on the model opts back into the injected one. A declared base manager must be built over a `TrackedQuerySet` subclass (`models.Manager.from_queryset(...)`); class creation raises `ImproperlyConfigured` otherwise, the scoped `RebacManager` included. It may add methods and refuse writes (an append-only queryset), but it must return every row: permission statements read a model's rows, and the write gates read their stored values, through `_base_manager`, so a base manager that filters rows would hide those rows from both. `rebac.E023` reports a declared base manager whose `get_queryset()` returns another queryset class or carries a filter. The base manager never applies actor scope to reads. Its `update()` of a watched column, foreign key or scalar, and its `delete()` run invariant 5d's backed-edge gate under the ambient actor; its `delete()` does not check `delete`. A reverse FK `add(bulk=True)` writes through it under the related manager's pin, and a collector `SET_NULL` under the actor of the delete that started it.
   Inheriting `_rebac_base` through `class Meta(Parent.Meta)` does not opt back into the fallback: parent models are still searched for a declared manager. Only a `base_manager_name = "_rebac_base"` written on the model's own `Meta` selects that opt-in.
3. `save_base` owner — create/write and field gates before consumer `pre_save` receivers.
4. `delete` owner — root gate and a deletion ContextVar carrying the root actor/bypass for collector children; explicit-sender `pre_delete` gates those children only. Owners batch identity tuple cleanup.
5. Queryset materialisation hooks (`_fetch_all()` and iterators) stamp the resolved actor onto every loaded instance. `from_db()` snapshots original field values for write checks.
6. `Meta` extension — the metaclass captures `rebac_resource_type`, `rebac_id_attr`, `rebac_default_action`, `rebac_subject_relation` and `rebac_display_fields` (the `REBAC_META_OPTIONS` tuple), strips them before Django's `Options` sees them, and re-attaches them on `_meta`. `rebac_subject_relation` makes `to_subject_ref(instance)` emit the model's object reference as a subject set (`auth/group:<id>#member`); `rebac.E011` checks the relation exists. See [proposal 0006](./proposals/0006-model-subject-identity.md). `rebac_display_fields` names the fields a row shows to a reader of a row that refers to it; it is read only under `REBAC_DISPLAY_FIELDS` ([Switchable read mechanisms](#switchable-read-mechanisms)). A model with no `Meta` of its own takes the Django options (`ordering`, `indexes`, `constraints`, `permissions`, verbose names and the rest of Django's `DEFAULT_NAMES`) of the first base that has a `Meta`, as Django itself does. The `rebac_*` options are per model: they pass to a child only through a `Meta` the child writes (`class Meta(Parent.Meta)`), never to a child with no `Meta`.

   [Proposal 0030](./proposals/0030-row-scope-through-keys.md#declaration-and-checks)
   adds `rebac_anchor` to the same `Meta` handling. For a generic pointer
   named `parent`, `{"parent": ("anchor_content_type", "anchor_object_id")}`
   names two stored fields for its physical end. `{"parent": "parent"}`
   reuses the pointer's fields when no possible parent declares an anchor.
   Use Django field names. The application maintains these columns. The
   library reads them for authorization only with verified readiness.

### Manager and queryset surface

```python
ActorLike = Union[SubjectRef, User, Group, "AnyRebacSubject"]
# Anything that can resolve to a <type>:<id> SubjectRef:
#   - django.contrib.auth User instance       → auth/user:<id>
#   - django.contrib.auth Group instance      → auth/group:<id>#member
#   - any class decorated with @rebac_subject   → <type>:<id>
#   - a SubjectRef passed through unchanged   (covers agents/grant, agents/agent,
#                                              auth/apikey, custom)

class RebacManager:
    # Runtime only: type checkers see Django's own getter, typed by the Django
    # plugin in use (QuerySet[M, M] under upstream django-stubs).
    def get_queryset(self) -> RebacQuerySet: ...

    # Primary, generic actor scoping. Accepts any ActorLike.
    def with_actor(self, actor: ActorLike) -> RebacQuerySet: ...

    # Typed shorthands — all eventually call with_actor() internally.
    def as_user(self, user) -> RebacQuerySet: ...
    def as_agent(self, agent, *, on_behalf_of=None) -> RebacQuerySet: ...
    def with_action(self, action: str) -> RebacQuerySet: ...           # override read-scope action
    def on_field_deny(self, mode: FieldDenyMode) -> RebacQuerySet: ... # allow/redact/omit/raise
    def for_write(self) -> RebacQuerySet: ...                          # write-target: row scope kept, field redaction off
    def readable(self, field: str) -> Expression: ...                  # a gated column as the actor may read it
    def rebac_select_related(self, *fields) -> RebacQuerySet: ...      # guarded to-one joins
    def rebac_prefetch_related(self, *lookups) -> RebacQuerySet: ...   # scoped protected prefetches

    def sudo(self, *, reason: str) -> RebacQuerySet: ...                # gated by REBAC_ALLOW_SUDO
    def system_context(self, *, reason: str) -> RebacQuerySet: ...      # framework-job bypass, NOT gated
    def scoped_for_write(self, *, reason: str) -> RebacQuerySet: ...
    def sudo_reason(self) -> str | None: ...
    def actor(self) -> SubjectRef | None: ...                           # introspection
    def effective_actor(self, *, strict: bool = False) -> tuple[SubjectRef | None, bool]: ...

class RebacQuerySet:
    def with_actor(self, actor: ActorLike) -> Self: ...
    def as_user(self, user) -> Self: ...
    def as_agent(self, agent, *, on_behalf_of=None) -> Self: ...
    def with_action(self, action: str) -> Self: ...                    # override read-scope action
    def on_field_deny(self, mode: FieldDenyMode) -> Self: ...          # override field-read deny mode
    def for_write(self) -> Self: ...                                   # write-target: row scope kept, field redaction off
    def readable(self, field: str) -> Expression: ...                  # a gated column as the actor may read it
    def rebac_select_related(self, *fields) -> Self: ...               # select_related + related read guard
    def rebac_prefetch_related(self, *lookups) -> Self: ...            # prefetch_related + scoped targets
    def sudo(self, *, reason: str) -> Self: ...                         # gated by REBAC_ALLOW_SUDO
    def system_context(self, *, reason: str) -> Self: ...               # framework-job bypass, NOT gated
    def scoped_for_write(self, *, reason: str) -> Self: ...
    def sudo_reason(self) -> str | None: ...
    def effective_actor(self, *, strict: bool = False) -> tuple[SubjectRef | None, bool]: ...

    def insert(self, obj): ...                                       # persist a prepared instance

    # Standard queryset ops with REBAC-aware overrides:
    def update(self, **kwargs) -> int: ...
    def delete(self) -> tuple[int, dict]: ...
    def bulk_create(self, objs, **opts): ...
    def bulk_update(self, objs, fields, **opts): ...
    def create(self, **kwargs): ...
```

The three actor verbs are sugar over the same primitive:

| Call | What it does | When to reach for it |
|---|---|---|
| `with_actor(actor)` | Resolves `actor` to a `SubjectRef` and pins it on the queryset clone. | The default. Works for any subject type. |
| `as_user(user)` | Equivalent to `with_actor(to_subject_ref(user))` for a Django `User`. | The HTTP request path: `Post.objects.as_user(request.user)`. |
| `as_agent(agent, on_behalf_of=u)` | Equivalent to `with_actor(grant_subject_ref(agent, u))` — constructs the conventional `agents/grant:<id>#valid` subject. The application must declare `valid` as a relation and provide its relationships. | Applications whose delegation schema uses this subject convention. |
| `with_action(action)` | Pins the permission used for read-side queryset scoping instead of `read` / `Meta.rebac_default_action`. | Alternate read views such as `credential_lookup`, `list_admin`, or capability-specific resolver scopes. |
| `on_field_deny(mode)` | Pins the field-read deny mode for `read__<field>` gates instead of the global setting. | Projection-sensitive paths that want `"omit"` while the global default stays `"allow"` or `"redact"`. |
| `for_write()` | `on_field_deny("allow")` named for intent: keeps actor row scope but turns off `read__<field>` redaction so a load-then-mutate target carries every column. | Resolving an update/delete target while `REBAC_FIELD_READ_MODE` is `"redact"`/`"omit"`, where a redacted column must not be hidden from the row being written. |
| `readable(field)` | An expression worth the column on rows where the queryset's actor holds `read__<field>` and `NULL` elsewhere, the value redaction shows. The column itself under a bypass, or when the model gates no such field. | Filtering, ordering, grouping or selecting a gated field under an actor whose access depends on the row, which the field read guards refuse on the column itself. |
| `rebac_select_related(*fields)` | Applies Django `select_related` and batch-checks selected REBAC-bound related rows before serialization. | To-one relation optimization when an unreadable related object should fail the field/query instead of leaking. |
| `rebac_prefetch_related(*lookups)` | Applies Django `prefetch_related`, rewriting bare protected lookups to `Prefetch(queryset=Related.objects.with_actor(actor))`. | Reverse, M2M, and to-many loading where protected children should be scoped rather than loaded via `_base_manager`. |

`as_agent(agent)` without `on_behalf_of` uses `to_subject_ref(agent)` unchanged. Its resource type and grants come from the consumer's identity and schema declarations. Passing `on_behalf_of=user` constructs a deterministic grant subject; it does not create a grant, intersect permissions or impersonate the user. Applications that use a different grant identity pass their own subject through `with_actor`.
The constructed grant ID is `v2_` followed by unpadded base64url of SHA-256
over four UTF-8 components in order: principal type, principal ID, agent type,
agent ID. Each component is framed by its unsigned 4-byte big-endian byte
length. The result is 46 ASCII characters, within the 64-character storage
limit and SpiceDB's object-ID character set. Subject relations (including
`#valid`) are carried separately on `SubjectRef` and are not hashed. Existing
grant IDs must be recreated along with their relationship tuples before using
the new helper.

`rebac_select_related()` preserves Django's to-one join optimization, then
checks every selected REBAC-bound related object in batches. If the actor cannot
read one of those joined rows, the queryset raises `PermissionDenied` before the
object can serialize. Admissions use the ambient `PermissionEvaluator`'s bounded
held-decision cache, shared with field visibility. Eligible decisions are kept
per target id, backend, schema and relationship generation, database, actor,
model and action. Sibling lists, nested prefetches, held-row completion and later
evaluations in that evaluator scope batch only undecided ids; every loaded copy
is still stamped, redacted and checked for hidden associations.
Outside an evaluator scope, each guard decides afresh. By default, live-backed
types, expiring relations, schemas with caveats and uncovered transactions also
decide afresh; `REBAC_EVALUATOR_SCOPE_REUSE` explicitly opts live-backed types and
transactions into reuse, with backing-write invalidation and rollback keys. A valid
`read_snapshot()` permits transaction-local reuse under the same eligibility
rules; a library relationship write ends its standing. Library relationship
writes change the decision generation, and observed policy publications change
the schema generation. `invalidate()` or a fresh evaluator scope forgets the
decisions. Eligible answers can survive an out-of-process write until that
boundary, as the evaluator's existing consistency contract allows. Bypass and
the separate relation actor of an explicitly sudoed queryset are unchanged.
Related-field projections such as
`.values("folder__name")` fail closed because they bypass model-instance
materialisation and cannot carry the related-object guard. `rebac_prefetch_related()`
is the to-many counterpart: it keeps Django prefetching, but protected bare
lookups are rewritten to actor-scoped `Prefetch` querysets using the related
model's default manager, never `_base_manager`.
Every requested path is retained after its protected prefixes, including
unprotected terminal relations and their explicit `Prefetch` queryset/`to_attr`.
Loading an unprotected tail does not bypass any protected intermediate relation.
Pickling a queryset strips its pinned actor and sudo reason, as instance
pickling does, without evaluating the queryset. It also clears cached results,
field-visibility state and prefetch completion so restored results are checked
again. The receiving process must establish its own trusted actor or bypass
context before materializing or mutating it.

A statement a queryset sends carries the scope decided for that evaluation,
where it runs: iteration, `len()`, `bool()`, `count()`, `exists()`,
`aggregate()`, `iterator()`, `aiterator()` and their async forms, whatever rows
the queryset holds. Whether a scope is applied is read from the query, never
from a result cache. The decision is `effective_actor()` (the queryset's own
pins, the actor a related manager took from its row, an ambient `sudo()` or
`system_context()` block, the ambient actor, `REBAC_ENABLED`) and the database
the statement reads, asked of the router once: the statement runs on the
database its scope was built for. The query carries the decision it was scoped
for, published with it in one assignment. A queryset already scoped for that
decision runs as it is, at the cost of one comparison and no statement;
otherwise its scope is built again for it, at the cost of building a clone's.
Embedded in another statement, in any position (a `filter()` or `exclude()`
condition, an annotation or `alias()`, an aggregate's `filter=`, `order_by()`, a
`Case`/`When`, a `Window`, a `FilteredRelation` condition, an operand of a set
combination, `values()` over an annotation, the right of an `In` lookup, as a
`Subquery()`, an `Exists()`, a django-cte body, a lookup on the queryset or on its `query`, or a deep
copy), a queryset that pins nothing of its own (no `scoped()`, `with_actor()` or
`sudo()` on it) is decided by each statement that compiles it, by the same rule.
Where that statement decides as the scope it carries was decided, the scope is
compiled as it is; otherwise it is resolved again into the statement, as Django
resolves a condition again when it compiles, its scope built for the statement's
decision and checked for the gated fields it reads with that decision's actor.
The native `QuerySet.query` property applies Django's deferred filters and
captures the queryset owner's pins. Consuming that query through its compiler,
including direct `sql_with_params()` or a CTE that bypasses expression resolution,
applies the same decision or refuses. Merely constructing a queryset requires no
actor. A REBAC set-operation root owns all its operands; a REBAC operand of a
plain queryset retains its own scope. This needs no third-party CTE patch.
It is resolved from copies of its conditions (the lookups of its `where`, and those
inside its annotations): Django assigns a lookup's sides in place when it resolves
a where tree, on lookups a clone shares with the query it was cloned from, and the
copies keep the statement the queryset is embedded in as it was, whoever compiles
it. The router is asked once for each embedded queryset where the statement
compiles; the field check before the statement compiles compares only the actor
and the bypass, to know whether to leave the check to the compile. A statement
whose root is already decided reuses that scope at compilation. One object embedded two ways, or read and embedded,
reads the same rows, whatever the enclosing queryset's own decision, and a
statement decided again sends, byte for byte, the statement built under its
reader. With no actor and no bypass in force, strict mode refuses the statement
with `MissingActorError`, as it refuses reading the queryset. `iterator()` and
`aiterator()` decide everything up to their first rows (the scope and its audit
row, the guards, the embedded querysets, the statement, which Django compiles
when the first rows are read) in the context they were called in, without the
evaluator scope they were called in if it has closed since, and keep that context
no longer than their first rows. The work done for each chunk runs in the context
that consumes it, as in 0.37.0: its prefetches are read there, so a caller's
`Prefetch(queryset=...)` that pins nothing takes the consumer's actor, while the
redaction and the related-row guards use the actor taken at the call.
If finishing a chunk raises or the caller ends the stream with `close()` or `aclose()`,
the iterator releases its cursor on the thread that read it before returning
or propagating the original exception.
`scoped()` pins the actor, or the bypass of the block it runs in, so an eager
queryset keeps its scope wherever it is embedded, as a queryset's own
`with_actor()` or `sudo()` does. What a scope pins when it is built is kept with
it: its policy, its caveat verdicts (taken from the stored caveat payloads under
that policy revision, with no request context), and inside an evaluator scope the
constant-arm witnesses decided then. A queryset read again in
another evaluator scope, or outside one, keeps them, as an eager `scoped()`
queryset does; they can leave rows out, never add one, until the scope is built
again. A covering witness admits every row only in its own evaluator scope
(`CONS.covered-read-scope`); elsewhere the scope rechecks the constant arms. A pin wins over ambient state at every evaluation, as at
the first: a `with_actor()` queryset evaluated in a later `sudo()` block reads
as its actor, and a `sudo()` queryset evaluated under `actor_context()` reads
every row. A related manager Django's prefetch filled holds the rows that read
admitted and its own query, never scoped: what it sends (`iterator()`,
`aggregate()`, a clone, an embedding) is decided like any related manager's
read, by the actor the manager took from its row, else the ambient state, and
without either raises `MissingActorError` in strict mode. A structural delivery
(`REBAC_STRUCTURAL_PREFETCH`) is decided only for an evaluation that reads its
rows inside the running prefetch, and lasts that evaluation: the queryset keeps
no delivered query, so whatever it sends next is decided again. The record of
admitted parents serves only the thread, and the asyncio task in it, that runs
the prefetch, and only until it ends: a context copied meanwhile delivers and
admits nothing. The
action is fixed on the queryset (`with_action()` returns a clone). A policy
revision published after the scope was built is not compared, which would cost
a statement: the scope's revision fence closes it, so it admits nothing until
it is built again (a clone, or another decision). Settings that only change
the statement's form (the switchable read mechanisms) are not compared either:
they change no answer.

A queryset keeps its result cache for the reader who read the rows, even
when the result is empty. The reader consists of the actor and bypass flag
returned by `effective_actor(strict=True)`. A pinned actor still wins over
ambient state. The same reader gets the same instances without a new read,
even if the database router would now choose a different database. For a
different reader the queryset discards the result and reads again as an
unevaluated queryset would, including its prefetches, field redaction and
`rebac_select_related()` guards. If the read or any of those steps fails,
it holds no rows.

This rule covers every use of the result cache by iteration, `len()`,
`bool()`, `in`, an index, a slice, `first()`, `repr()`, `contains()`, `count()`,
`exists()` and their async forms.
In strict mode each raises `MissingActorError` without an actor or bypass,
even on a populated result cache. `iterator()`, `aiterator()` and `aggregate()`
still decide their scope anew. What a scope pins when built is unchanged.

A related manager that Django's prefetch filled keeps the rows that read
admitted. It still redacts and guards them for its actor on first use and
keeps none if that fails. Re-pinning an instance leaves its loaded values,
cached relations and prefetched rows intact.

A queryset whose permission scope cannot be built (any exception while it is
built: a `SchemaError`, a failed statement, an interrupt) raises and keeps no
part of it: evaluating the same queryset again, embedding it (`Subquery()`,
`Exists()`, a lookup on its `query`) or copying it builds the scope again, so
it raises again or reads what the scope admits, never unscoped rows. The scope
is built on a copy of the query, which replaces the queryset's own only once
complete, and each evaluation runs the query it decided. Two threads that
evaluate one queryset object therefore never run a statement scoped for
another decision or for none. The reader check and Django's use of the result
cache after `_fetch_all()` returns are separate steps. Another thread can
replace the rows between them. Use separate queryset objects for concurrent
readers.

### `with_actor` vs `sudo` — distinct verbs

[Borrowed from Odoo's `with_user` / `sudo` distinction. Adapted with mandatory `reason` and a generic actor type.]

- `with_actor(actor)` — re-evaluate all checks **as** `actor`. The originating actor (`current_actor()`) is unchanged — `with_actor()` does NOT mutate the ContextVar; the new scope lives on the queryset clone. Audit events record both the originating actor and the queryset's pinned actor. Mirrors Odoo's `with_user(u)`, generalised to any subject type.
- `sudo(reason=...)` — request-path bypass of all REBAC checks. `current_actor()` still returns the originating subject; only `is_sudo()` flips. Mirrors Odoo's `env.su` / `env.user` independence. Mandatory `reason`. With `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`, every public bypass is audited at first use: block at entry, queryset at evaluation or write, instance at check or write. Rows follow the enclosing transaction's commit or rollback. **Gated by `REBAC_ALLOW_SUDO`** — strict tenants disable it.
- `instance.unsudo()` — clears only a per-instance sudo pin and returns the instance. It does not bind an actor; use `with_actor(actor)` when the intent is to leave sudo under a concrete subject.
- `system_context(reason=...)` — same bypass semantics as `sudo()` (same block-scoped audit kind, same reason requirement, same non-propagation through traversal), but intended for framework-owned jobs running outside a request: migrations, fixture seeders, asset loaders, scheduled maintenance. **Not gated by `REBAC_ALLOW_SUDO`** — a tenant who has disabled request-path sudo still needs to run migrations. Choose `sudo()` for request-path elevation (admin views, override layer); choose `system_context()` for framework jobs.

**Write row scope.** `queryset.scoped_for_write(reason=...)` selects the
same rows that `update()` and `delete()` select for their gates. It pins
the resolved writer, the queryset's action and the write database for
this read, preserving filters. It exposes unredacted stored values for
history and key selection. `filter()`, `values()` and `select_for_update()`
retain that scope. Use `statement_keys()` on this queryset inside the
write transaction. Row selection grants no permission to mutate a row.
Keep the write on the original queryset so its action and field gates run.

The reason must be nonblank even when ordinary sudo reasons are optional.
With enforcement active, missing authority raises `MissingActorError` in
both strict modes. An effective queryset or ambient `sudo()` or
`system_context()` retains its unscoped row selection. A pinned actor still
wins over an ambient bypass. The read-only clone gets the supplied reason
and an independent audit entry. The original writer retains its own pins.
An unenforced deployment retains its ordinary unrestricted selection.

The clone refuses mutations and `raw()` with `TypeError`. Its rows carry no
instance sudo pin. Binding a new actor or bypass explicitly replaces this
scope. Pickling drops the scope and cached results. A bypass audit row
is written only when `REBAC_AUDIT_ENABLED` and `REBAC_AUDIT_BYPASSES`
are both on. It records the resolved writer even without an ambient actor,
and the ambient origin at use. The private engine captures stay unaudited.

**Bypass audit granularity (with `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`).** A block-scoped `sudo()` or `system_context()`
emits one `KIND_SUDO_BYPASS` row at each entry. An explicit queryset bypass
is an entry: the querysets derived from one `sudo()`, `system_context()` or `scoped_for_write()`
call (by `filter()`, `values()`, `get()`, `count()`, `update()`, `delete()`
and every other clone) share it. It emits one row when the first of them takes
effect (eager scope application, direct evaluation or write) for each actor
and evaluator scope, the request: a class-level queryset that views clone per
request is audited in each request, with that request's actor. Outside an
evaluator scope, once per actor for the entry's life: a long-running process
(Celery tasks, Channels consumers) opens an evaluator scope per unit of work,
or a module-level entry it derives querysets from is audited once per actor
per process. A row written inside a transaction counts
only if that transaction commits: after a rollback, of a savepoint too, the
next use writes it again. A queryset that `scoped()` pins inside a `sudo()`
block keeps the block's bypass after it closes: it is an entry of its own,
audited when it takes effect outside a block (embedded, with each statement that
executes it). A queryset embedded inside a block that pins nothing of its own, in
any position, is decided by each statement that compiles it: inside the block,
the block's bypass, covered by the block's row; outside it, the actor in force
there, with no bypass to audit (without strict mode and with no actor, every row,
unaudited as any read with no actor is). A queryset evaluated inside a block and embedded
after it has its scope decided where it is embedded, as a lookup or a write on it
is. When a bypass queryset is embedded in another
statement, each execution audits every distinct `(entry, reason)` pair it
renders, even if that pair appears in several filters, annotations or `Exists`
expressions. A count followed by a list read audits the embedded entry twice.
Nested entries retain separate events even when their reasons match.

An instance `sudo()` call owns the same kind of audit entry. Its validation,
checks, saves and deletes share one row per actor and evaluator scope. A
rolled-back row does not count: the next use writes it again, including after
a validation failure or a database `IntegrityError`. Calling `sudo()` again
starts a new entry; `with_actor()` and `unsudo()` clear the bypass, and
pickling removes the entry along with the actor and reason.

A statement whose Query class REBAC owns (a REBAC or tracked queryset's query,
including a base manager's, a plain Django `Query` that received a REBAC
subquery, the `UpdateQuery` of an `update()` and the key pre-select an UPDATE
runs as a statement of its own) collects the embedded entries while it executes
and writes their rows only after it succeeds. Rendering its SQL alone (`str(queryset.query)`)
writes nothing; neither does a statement optimized to `EmptyResultSet` or one
that fails. A statement of a Query class REBAC does not own (an `InsertQuery`
carrying an expression value, the `DeleteQuery` of a collector fast delete, a
third-party class), and a plain Django queryset's statement whose REBAC
subquery Django resolves only while compiling it (an `ORDER BY` expression),
has no execution to observe: its embedded bypass is audited
when it renders, so an elevated read never runs without a row, at the cost of
a row for a render that is not executed. Events record the reason and current
actor when written and follow the transaction's commit or rollback.

What `sudo()` does NOT bypass:
- App-layer `clean()` validators.
- Application code's explicit `if user.is_staff:` checks.
- Signals attached to `pre_save` / `post_save` that aren't part of the REBAC pipeline.
- `@require_permission` decorators that resolve their own actor.

`@require_permission(..., actor_arg="actor", resource_arg="resource")` binds
those names through the decorated callable's native signature, so positional,
keyword, instance-method, class-method, static-method, and defaulted arguments
have the same meaning. A configured explicit actor is always checked and takes
precedence over ambient sudo; an explicit or defaulted `None` actor fails closed
instead of falling back to ambient scope. Ambient sudo bypass applies only when
the decorator has no `actor_arg`. Named actor and resource arguments must be
declared parameters of the callable.

**An instance or queryset sudo pin does NOT propagate through relationship traversal.** A scoped related read keeps a pinned actor when present; otherwise it observes ambient `sudo()` / `system_context()` just like another read in that block. Native to-one field redaction uses a traversal-only reader or carrying actor pin, then ambient relation scope. Rows loaded by bypassed querysets retain a distinct native-read bypass marker. An instance sudo pin leaves its carrying reader intact; the reader never pins related writes or checks. In Odoo, `record.sudo().lines.user_id` carries the record's sudo pin through every traversal. We don't do that — see [§ Lessons from Odoo 19 — footguns we avoid](#lessons-from-odoo-19--footguns-we-avoid).

### Three actor-resolution paths

The queryset and instance APIs expose the same observer:
`effective_actor(strict=False) -> (actor, is_unscoped)`. The second tuple
member means "this resolves to unscoped/bypass evaluation", not specifically
"sudo"; it is true for explicit sudo, ambient sudo when no actor is pinned, and
non-strict no-actor fallthrough. In default observer mode a strict no-actor
state returns `(None, False)` rather than raising; materialisation and write
gates call the strict path and raise `MissingActorError`.

With enforcement off, it instead returns `(reader, True)`: row and relation
operations prefer their pinned actor, then the ambient actor, even under sudo;
ambient operations ignore pins. Without either identity it returns `(None, True)`.
`rebac.relation_loading.relation_actor(queryset)` observes that relation reader
without deciding permission or issuing queries. It reports identity only; use
`effective_actor()` when the caller also needs the bypass decision.

`rebac.actors.resolve()` owns the shared precedence and strict-mode error for
row, relation, and ambient operations. Querysets handle aggregate fail-closed
and bypass-audit timing; instances handle insertion scope and, when auditing is
enabled, emit their own lazy bypass audit after resolving an explicit instance sudo.

Resolution order when enforcement is on:

1. **Per-queryset or per-instance sudo**, set via `.sudo(reason=...)`. Bypasses scoping; logs a structured audit event when `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`.
2. **Per-queryset or per-instance actor**, set via `.with_actor(actor)` / `.as_user(user)` / `.as_agent(agent, on_behalf_of=u)`. Stored on the queryset or instance — not on a ContextVar — so it survives chaining and DOESN'T leak across queryset boundaries. A related manager transfers its source instance's pin to its own fresh queryset after an explicit queryset pin.
3. **Ambient sudo**, set by `with sudo(...)` / `with system_context(...)`, only when no explicit actor is pinned.
4. **Implicit from `current_actor()`**, the contextvar populated by middleware (see [§ Middleware](#middleware)) or explicit task actor scopes.
5. **Falls through to** `REBAC_STRICT_MODE` handling: `True` → raise for gates/materialisation; `False` → full visibility for ordinary row scope. Eager aggregate scopes and guarded `rebac_select_related()` reads fail closed without an actor in both strict modes. Ambient sudo still bypasses those reads.

A pinned actor (path 2) **always wins** over ambient state (paths 3-4) — there is no path by which ambient sudo or the ambient actor ContextVar can override an explicit `.with_actor(...)`. This is the inverse of Odoo's `allowed_company_ids` ambient-scope precedence; we want the explicit local scope to be the authoritative one. If code truly wants bypass inside an elevated block, it must call `.sudo(reason=...)` on that queryset or instance.

**Critical: scope sticks across writes.** A queryset created with `with_actor(actor)` produces instances tagged with that actor; `instance.save()` re-checks against the same actor, regardless of what `current_actor()` says now. This is the Odoo `with_user(...)` invariant translated into Django — the actor follows the recordset.
Re-pinning an instance (`instance.with_actor(other)`) changes what it reads and writes next, not what it already holds: the rows of a prefetched related manager, a cached forward relation and the field values it loaded are not checked again for the new actor, as Django keeps held rows.
Only a REBAC queryset or `RebacMixin` instance can carry that pin; an unrelated
tracked model's callable attribute named `actor` does not become an actor scope.

### CRUD enforcement matrix

| Operation | Permission checked | Where |
|---|---|---|
| `Model.objects.all()` / `.filter(...)` / `.get()` / `.count()` / `.exists()` | `read` (or `Meta.rebac_default_action`; override per chain with `.with_action(action)`) | The queryset injects `LocalBackend`'s compiled permission predicate. |
| `Model.objects.create(**fields)` | `create` on the proposed row's forward relations | Constructs the instance and delegates to `insert()`. |
| `Model.objects.insert(obj)` | `create` on the proposed row's forward relations | Pins queryset scope on the prepared instance; the `save_base` `check_new` gate authorizes the insert. |
| `Model.objects.bulk_create(rows)` | `create` on each proposed row's forward relations | Every candidate is preflighted before Django issues insert SQL. |
| `instance.save()` (loaded/non-adding instance) | `write` on the row | `RebacMixin.save_base`, before consumer `pre_save`. |
| `instance.save()` (new instance) | `create` on the proposed row's forward relations | `save_base` projects the constructed candidate into `check_new`. |
| `instance.check_candidate(action)` | `action` on the proposed row | [Candidate preflight](#check_new--preflight-against-not-yet-persisted-resources) on the write alias, including inherited resource tables for `write`. |
| `instance.check_access("create")` / `has_access("create")` (new instance) | `create` on the proposed row's forward relations | The same projection into `check_new`, on the instance as it is now: without a caveat context it is the decision the save gate makes on the same alias, so a caller can check before validating or saving. What `save()` prepares later (an override, Django's refresh of a related object saved after it was assigned) is not seen. A context the caller supplies is used, though `save()` supplies none; a `consistency` the backend refuses is refused, and the candidate's reads take none. It can answer `CONDITIONAL_PERMISSION`, and raises what the projection raises (an invalid field value, an unavailable related row, `SchemaError` or another error from `proposed_relationships()`), as the save gate would. Any other action on a new instance asks the model-level sentinel; a loaded instance is checked as the row it is. |
| `instance.check_save(*, using=None, update_fields=None)` | What the instance's first save through `save()` with the same arguments meets at the gates | Runs `save()` itself (the model's override; Django's preparation: a deferred instance's loaded fields, the key of a related object saved after it was assigned, the checks on `update_fields`; the redacted rewrite; the gates: the create candidate, or `write`, `write__<field>` on changed fields, a moving edge, expression reads, redacted writes, and the backed-edge gate) inside a transaction on the write alias that it rolls back, and stops where Django would send `pre_save` and write. `HAS_PERMISSION` when that save passes the gates or writes nothing, `NO_PERMISSION` with the denial's reason otherwise, even when an override swallows the denial. Nothing is audited inside: the instance's own bypass is taken before, and audited when `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`; another bypass is left for the real save; no denial is audited. Other model instances the override saves get back their primary key and state. Not covered: a second save of the instance in the same override, `pre_save`/`post_save` receivers, effects outside that transaction (another alias, a durable block, anything outside the database). A caller that runs validation with more access than the actor (unique checks under `system_context`) asks it first, so validation never answers for a save the gates would refuse. The verdict covers the fields the save writes: without `update_fields`, `save()` leaves the fields redacted at load out of the write, even when assigned, and the check passes without them. Such a caller excludes the fields the actor may not read from the validation (`instance.validate_unique(exclude=redacted_fields(instance))`), or it answers for values the actor can neither read nor write. |
| `instance.delete()` | `delete` on the row, and `write` on the declaring rows of every backed edge the collection changes | `RebacMixin.delete` and the collection owner, before any row is removed; explicit-sender `pre_delete` checks rows a collection no owner started reaches. |
| `Model.objects.update(**kwargs)` | `write` on each affected row and every resource row whose backed FK edge changes | Under an actor the statement acts on the rows the queryset's scope admits (its action, `read` by default), the rows `count()` counts: a row outside the scope is not part of it, is neither checked nor written, and never causes a refusal. The primary keys of the rows in scope are selected; every one must be in the actor's `write` scope, and in `write__<field>` for a gated field it sets, or the update raises; exactly those rows are written, by key (see [Writes](#writes)). When the update touches a column the policy reads, the selected rows are gated from their stored values against the value each is assigned; an expression is decided on the value the database computes for each row, and that value is what the `UPDATE` writes (see [Writes](#writes)). A watched column of a multi-table parent assigned an expression through the child is refused. Under an actor, `.distinct(*fields).update()` raises `TypeError`, as Django's `delete()` does: the rows `DISTINCT ON` selects are not the rows the UPDATE writes. |
| `Model.objects.delete()` | `delete` on each row, and `write` on the declaring rows of every backed edge the collection changes | The same rows: under an actor, those the queryset's scope admits, selected by primary key. Every one must be in the actor's `delete` scope, or the delete raises; exactly those rows are deleted, by key. Django's collector gathers the cascade first; every resource model it reaches outside those rows is checked for `delete` as one batch for the same actor before any row is removed. |

For an automatically created M2M through table, a `RebacMixin` owner needs
`write` on its row even if the table backs no relation. When the table is
watched, `add` / `remove` / `set` / `clear` also check every
resource type that owns an affected backed edge, including reverse-manager and
symmetrical self-M2M calls. The related manager preflights the changed pairs once
outside Django's own atomic block so denial audit survives that rollback.
Its `set()` wrapper accepts Django's positional and `objs=` keyword forms.
The `m2m_changed` receiver gates related-manager writes the wrapper has not
already gated, and queryset writes through
the auto-created through model's `objects` manager (`bulk_create`, `update`,
queryset `delete`) are gated; the related-manager wrapper exempts
only the exact pairs it already gated, as inserts or deletes, so rows a
consumer `m2m_changed` handler writes during the call are gated on their own.
Instance-level through `create`, `save`, `get_or_create` and `delete`, the
through model's `_base_manager`, and related-manager calls from multi-table
children apply the same gate. Auto-created through models skip Django signals,
so the installed `save_base`/`delete` owners run before SQL. Through gates use the changed FK pairs and
their source rows rather than the whole through table.
The carrying actor wins over ambient context, an ambient `sudo()` included:
the call runs as that actor with no ambient bypass in effect, so a write a
consumer `m2m_changed` handler makes during it is gated as the carrying
actor's. Instance sudo does not propagate to the related manager.
Related-manager querysets read through the source
instance's actor pin, including the current-member read in M2M
`set(clear=False)`. The related manager transfers that pin only while building
its own fresh queryset; Django's shared database-router `instance` hint never
grants authority to a caller-owned or reused queryset. Root instances are
stamped before Django prefetches, in queryset evaluation and in each chunk of
`iterator()` and `aiterator()`, so a cached related manager has the same
carrying actor on every path. The iterators stream their chunks: each chunk is
stamped, prefetched, redacted and guarded before it is yielded, with the root
and relation actors resolved when `iterator()` or `aiterator()` is called. A
chunk consumed later, after the actor context closed (a streaming response) or
under another ambient actor, is still read and guarded for the actor at call
time. Without that pin, related-manager
reads resolve ambient authority in relation mode; in non-strict mode, no actor
falls through to full visibility, as ordinary root reads and backed M2M writes
do. A block-scoped sudo bypass does apply when no actor is pinned, including
`rebac_prefetch_related()` and guarded `rebac_select_related()`.
`rebac_prefetch_related()` scopes protected lookups to the root's pinned actor.
A later `with_actor()` call rebinds querysets that inherited that root actor.
An unpinned caller-supplied `Prefetch` queryset in plain
`prefetch_related()` keeps its own scope: its ambient actor or sudo block is
resolved when it runs, and reusing it never inherits the root's pin. Explicit
actors on caller-supplied `Prefetch` querysets remain authoritative. Protected
`rebac_select_related()` reads and projections with no actor and no sudo fail
closed even when `REBAC_STRICT_MODE=False`: instance loading raises
`MissingActorError`, and a related-field projection raises `PermissionDenied`.
Without an actor, strict mode raises `MissingActorError` for a write that an
affected type with permissions gates; an unwatched through table without a
REBAC owner needs no gate. The backed-edge gate of every other write path,
and the actor each one decides for, is listed under [Writes](#writes).
Tracked-model and base-manager `bulk_create(update_conflicts=True)` refuses
updates to watched backing columns, because the insert candidate cannot
identify the old edge of a conflicting row; checked saves or explicit sudo are
required.

`RebacMixin._base_manager` reads every row, unscoped. Its writes to a watched
column, foreign key or scalar, check the rows' own `write` and the declaring
rows under the ambient actor; its `delete()` skips the `delete` check, as
Django's infrastructure does, and keeps the backed-edge gate. Its
`bulk_create()` checks no `create` and gates the watched columns of each row
it inserts, under the ambient actor (a row's own pin); an upsert
(`update_conflicts=True`) whose `update_fields` name a watched column is
refused unless bypassed, as a tracked model's is. A reverse FK or
GenericRelation `add(bulk=True)` writes through it under the related
manager's pin, which outranks an ambient `sudo()`; the ambient state is
restored when the call returns or raises.

A `bulk_update()` of a watched column, and an `update()` assigning any
expression to one, are decided on the values the database computes for each
row, as [Writes](#writes) describes: there is no reading of a `Case` in
Python, so any arm shape is accepted and decided on its result. All of a
`bulk_update()`'s batches run in one transaction, which a denied batch rolls
back.

Write-expression read guards inspect the expression as Django resolved it:
a `Q` inside a `When` is a tree of lookups, and an `F()` over an annotation or
an alias is that annotation. In a write to a model with gated fields,
`RawSQL`, `extra()`, a caller-supplied SQL template and a subquery over gated
fields are refused wherever they appear in that tree, by queryset `update()`
and by instance `save()`.

`QuerySet.explain()` applies the same actor scope as the query it describes.
`RebacQuerySet.raw()` (also exposed on its manager by Django) cannot attach a REBAC scope to arbitrary SQL and therefore
requires ambient sudo or `system_context`; it raises in ordinary actor scope
and raises `MissingActorError` without an actor in strict mode. With `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`, explicit queryset
sudo on `raw()` emits one bypass row, an ambient sudo block emits its row
at entry, and a `scoped()` queryset made in that block emits its own row if
its bypass is first used after the block exits. All these rows are suppressed
when bypass auditing is off.

**Failure mode for writes:** *all-or-nothing* over the rows a write acts on. A bulk `update()` or `delete()` under an actor acts on the rows its queryset's scope admits; any of them denied raises and rolls back. A row outside the scope is not part of the write: a filter that matches only such rows writes nothing and returns `0` (`(0, {})` for `delete()`), as when nothing matches, and a row outside the scope never decides whether the statement's rows are refused. A cascade reaches beyond the statement: a delete checks every row it cascades to for `delete`, one batch per collected resource model, before any row is removed, so deleting a row whose dependent row the actor cannot read can refuse, and Django's `PROTECT`/`RESTRICT` errors name the protected rows. **Failure mode for reads:** denied rows are absent from the queryset; no raise. List endpoints return `[]` rather than 403 when the user has no rows.
Write expressions, including `F()` on an instance or in `update()` and
`bulk_update()`, may read columns before writing their result. If a source
column has a `read__<field>` gate under the active field-read mode, every
affected row must grant that read; otherwise the write is denied. Bulk denial
messages report the action without identifying or counting rows outside the
actor's read scope. `OuterRef` columns inside subqueries are reads of the
destination row and pass through the same field gate, even when the inner
query's model has no REBAC field gates. `RawSQL` and nested opaque SQL expressions
are refused for writes on models with gated fields because their source columns
cannot be enumerated. A concrete parent column of a multi-table-inheritance
resource is checked against that child's field-read gate on both queryset and
instance writes.

Actor-scoped `bulk_create(update_conflicts=True)` raises `PermissionDenied`
before writing: a proposed-row create check cannot authorize updates to existing
rows or their protected fields. Use checked instance saves for those updates,
or explicitly bypass with `.sudo(reason=...)` for a trusted bulk import.

### Lazy permission projections

`permission_expression(model, action, *, actor)` returns a Django Boolean
expression: whether `actor` definitely holds `action` on each row of the
query. It captures the explicit actor at construction and never takes
authority from an ambient actor or `sudo`. Constructing it reads nothing. The
executing database and the policy bind when its SQL is compiled, so it is the
one permission predicate whose policy is chosen at compilation: compiling it
reads the schema revision, unless an evaluator scope has pinned it, and the
caveat-verdict rows of the permission, and a policy published since
construction applies. A queryset scope instead pins
its policy when the queryset owner builds it.

The owning model must be the query's model, its proxy equivalent or a
multi-table ancestor. Django's own metadata resolves the identity column
before compilation, so cloning and relabeling keep its alias; an ancestor is
correlated through `OuterRef` over the same parent path. For the query's own
model the backend's `permission_expression` hook embeds the lower-bound scope
predicate on the resolved identity, with no join. An ancestor, or a backend
without the hook, uses an actor-scoped correlated queryset. Denied and
conditional answers and SQL NULL project false. The policy fence and every
fact remain predicates of the executing statement; no answer is remembered.


A row may supply its own actor with `SubjectIdentity(subject_type, identity)`
as the explicit `actor` argument. The type names a registered, concrete
subject model. Supply an `F` or `OuterRef` resolving to a stable database
column in that model's native identity column type. An annotation is accepted
only when it resolves to a column. Computations, constants, and subqueries
are rejected as identity operands. This form supports the permission owner's
own model and its proxy equivalents. Using it on a multi-table descendant
with an ancestor as owner raises `ValueError`; a subquery over the ancestor
can carry an explicit correlated reference.

This is the same lower-bound decision for a varying subject. At compile time
the policy and caveat verdicts bind through the existing read operation.
Actor-specific profiles, witness shortcuts and kept decision statements
cannot specialize the row-dependent operand. The native and wire identity
operands and their dependent id sets are kept inside the embedding's own
query boundary. Identities named by the permission's reachable relations receive disjoint specializations so
a denial by a fixed identity can never fall through to the general branch.
Null, empty and wildcard concrete identities fail closed; unresolved caveats
remain false. Disabled enforcement still projects true. Neither case reads
authority from an ambient actor, superuser or sudo.

### Field-level read gates (`read__<field>`)

Permissions named `read__<field>` gate a field only when `<field>` resolves to
a concrete model field. Names that resolve to no field, such as `read__direct`,
remain ordinary permissions, can be used in permission expressions, and produce
no diagnostic. Names that resolve to an existing field without a column are
refused by `rebac.E032` as described below. Field gates are enforced after a
queryset has been row-scoped and materialised. The schema syntax is unchanged: `read__title`,
`read__salary`, and `write__title` are ordinary permission names. The shared
schema accessor `field_gated_actions(definition, verb)` discovers both read and
write field gates so the two paths cannot drift. Both gates read the installed
schema through the active backend's `schema()`: a backend without a usable one
is an `ImproperlyConfigured` error and an exception from `schema()` propagates,
so neither gate ever decides "no gates" for want of the schema.

Field enforcement is opt-in through `REBAC_FIELD_READ_MODE` or
`.on_field_deny(mode)`. Modes are:

| Mode | Behavior |
|---|---|
| `"allow"` | Default. Do not enforce `read__<field>` gates. |
| `"redact"` | Set denied fields to `None` and record `_rebac_redacted_fields`. |
| `"omit"` | Same redaction computation, plus `_rebac_omitted_fields` so serializers can drop the key. |
| `"raise"` | Accepted for forward compatibility, but currently degrades to `"redact"` and emits `rebac.W008`; descriptor-level raising stays with the 1.x `Meta.protected_fields` roadmap item. |

Consumers inspect a loaded model's redaction state through
`rebac.field_visibility.redacted_fields(instance) -> frozenset[str]`. Unmarked
models return an empty set; the accessor does not re-evaluate permissions or
query the database. The `_rebac_redacted_fields` marker the table above names
is what the accessor reads; read it through the accessor, not by name.
`rebac.field_visibility.omitted_fields(instance) -> frozenset[str]` similarly
returns fields a serializer should omit in `omit` mode, and an empty set for
unmarked instances. Neither accessor runs queries.

With field redaction enabled, annotations, aliases, and aggregates that read a
protected column raise `PermissionDenied`: scalar SQL results cannot carry
instance-level redaction. The same guard rejects projections of protected
`rebac_select_related()` paths, even through aliases or an explicitly sudoed
root without ambient sudo. An ambient sudo block permits these projections
when no actor is pinned. `.for_write()` retains its explicit bypass of root field redaction.
The guard reads what a query selects: its columns and its computed values.
A column is protected by the model it is read from, so a projection is
refused for a protected field of the queryset's own model and for one of a
model it joins (`values("folder__name")`, `annotate(n=F("folder__name"))`);
one that selects only computed values that read no protected column is not
refused. A set combination (`union()`, `intersection()`, `difference()`)
runs its operands and returns the columns of each, so every operand is read
as Django will select from it, nested combinations included: an operand
without a projection of its own takes the combination's, and one with a
projection keeps it whatever the combination is asked for afterwards. Where
the combination returns model instances, an operand's rows become instances
of the first operand's model column by column, and a protected value can
land in a field that is not redacted. The library works out no column
layout: when a model involved has a protected field, or `select_related()`
is used, such a combination is refused unless every operand loads every
field of the one model, without `only()`, `defer()` or `select_related()`.
Combine `values()` projections instead.

Traversing a relation counts as reading the fields its joins compare. For
each join on a selected or clause expression's path, both key columns
(`Join.join_fields`, the fields behind `join_cols`) and the columns in
`get_extra_restriction()` are attributed to their owning models. Thus
`values("folder__parent")` reads the local `folder` key as well as the
folder's `parent`, and reverse traversal reads the same foreign key on the
related model. A primary key remains ungated. GenericRelation traversal also
reads the GenericForeignKey's object-id and content-type columns, including
the content-type condition Django adds to the join.

Scalar projections through a denied relation are refused in `redact`, `omit`
and `raise`, exactly like projecting its key directly. Instance loading with
`select_related()` or `rebac_select_related()` instead redacts each loaded
model's gated fields, including intermediate relations, for nullable and
non-null to-one keys alike. A database-constrained non-null FK's INNER join
preserves the root rows and does not turn ordinary loading into a clause read.
A denied foreign key and its cached related object both read as absent: exposing the related
instance's primary key would expose the hidden key. `omit` also marks that
field for omission; `raise` retains its documented redaction behaviour.
Reverse to-one caches are hidden when the related row's joining field is
redacted, by Django's forward-field descriptor. Ordinary `select_related()`
uses the root queryset's actor and bypass decision for field redaction: a
sudo or system queryset does not acquire an ambient actor's field redactions.
It still does not enforce related row permissions; `rebac_select_related()`
retains its additional relation-scope check, for which a root sudo pin does
not propagate. Its related rows are still checked and redacted for the
relation actor. An ambient system/sudo block without an actor pin covers both.
When native and guarded loaders are mixed, only the guarded paths (including
their ancestors and descendants) use the relation actor for field redaction;
the other native paths keep the root decision, including its bypass. Iterators
capture both decisions when called.
FilteredRelation joins selected by alias are resolved during inspection,
before SQL compilation. Their conditions obey the clause rule, including
their join keys. An alias with no protected clause read follows the same
instance-redaction rule as its relation, and its loaded instance's own fields
are redacted too. A selected alias spanning several hops is treated as a
scalar projection of those keys: intermediate instances need not be loaded
and cannot carry their per-row redaction.
A reverse one-to-one alias whose forward key has a field gate is also set to
`None` when unmatched: attribute presence cannot distinguish an unmatched
alias from a hidden one. An allowed matched instance remains visible.
Forward prefetches use Django's keys before instance redaction, then the same
foreign-key redaction hides their cached related object. A forward
`Prefetch(..., to_attr="...")` alias is also set to `None` when its source
key is redacted; these aliases live outside Django's relation caches.
For a GenericForeignKey, either its `ct_field` or its `fk_field` being
redacted hides the alias. Reverse prefetches
that filter on a gated key are refused like any filter on that key. Ungated
prefetches retain Django's key selection and actor scoping.

A many-to-many field itself has no concrete column: `read__<m2m>` does not
gate its through table, and `rebac.E032` reports such a declaration as an
error in installed sources or the active schema. The same check reports
GenericRelation, GenericForeignKey, reverse FK, reverse one-to-one and other
existing fields without a column; these declarations likewise provide no field
protection. Names that resolve to no field are ordinary permissions, with no
check diagnostic. Concrete field names, attnames, `pk` and inherited fields are
accepted.
To protect a through key, declare the field gate on
the through model's resource type. Traversal in either direction then reads
both concrete through keys and every intervening relation key, under the
same clause and projection rules. Auto-created through models have no
resource type and therefore no field gates of their own.

Lazy forward to-one access, including GenericForeignKey, and native to-one
prefetch use Django's unscoped `_base_manager`, preserving row visibility.
Reached instances carry a traversal-only reader and field-deny mode and pass
through the same field-redaction owner as plain `select_related()`. This reader
continues through ungated intermediates, but does not pin `save()`, `delete()`,
`check_access()` or related managers. Those retain their 0.50.2 actor resolution.
Root queryset rows and guarded `rebac_select_related()` paths retain their
write/check actor pin. Serialization strips both reader and actor authority.
A reverse one-to-one
whose forward key is redacted behaves as a missing row: lazy access raises
`RelatedObjectDoesNotExist`, and native prefetch caches no related instance.
Refreshing the root clears its relation caches as Django normally does; the
next lazy read applies the same rule. Redaction also hides a `ForeignObject`
cache when any local joining column is hidden, including after refresh. A
GenericForeignKey cache is hidden when either backing key is hidden.

These hooks extend Django's related-object descriptors, installed during model
preparation only when either endpoint is resource-bound; every generic descriptor
is prepared because its target can be a resource-bound model. They do not change
consumer field classes, the base manager, or related-row permission scope.
Joined intermediates are stamped before Django prefetches a deeper path;
redaction follows loading so it cannot corrupt Django's matching keys.
Caller-supplied `Prefetch` querysets retain their own scope and materialisation.
Use the explicit REBAC loaders when related-row admission is required.

Under `REBAC_DISPLAY_FIELDS`, a caller-supplied `Prefetch` level of a to-one relation
(a forward foreign key or one-to-one, or a reverse one-to-one) whose model declares
display fields is delivered as a joined row is, for the queryset's actor. `fallback`
keeps the rows the queryset reads and adds, as display rows, the rows its own filters
select that the actor may not read; `True` delivers every row its filters select as a
display row, unchecked. `rebac_prefetch_related()` levels are such levels, so they
deliver display rows too. To-many levels are not delivered.

- **Which rows.** The rows the filters select are found by one internal capture of
  the same queryset, made only when a listed instance's target is missing
  (`fallback`) and narrowed to the missing keys. The capture is used only to say
  which rows exist: each display row is read again by its key through the base
  manager, in the same statement, with none of the caller's annotations, joined
  rows, projection or ordering, so it carries only its key and declared display
  fields and no read bypass. A target the caller's filters exclude stays absent.
- **What a level may filter on.** Field read gates refuse the level's filters as
  they refuse the queryset's own, in both modes. Such a level may also filter,
  group or deduplicate only on the model's key (or resource id), the relation's
  matching key and its declared display fields; a condition on any other column,
  or across a relation, raises `PermissionDenied`, since which display rows exist
  would reveal it. The filters of the target's default manager are the level's
  filters too: declare such a column (an archive flag, say) a display field. Every
  subquery in what decides the level's rows, at any depth (its conditions, a filter
  on an annotation included, its grouping, deduplication and filtered relations,
  and the same in each such subquery), must be scoped to the actor or carry its own
  `sudo()` or `system_context()`, as the statement will compile it; one that is not,
  even over a model without a resource type, raises `PermissionDenied`, since the
  rows it selects decide which hidden rows are delivered. That refuses a plain or
  base-manager queryset (also as the queryset given to `Prefetch()`: pass
  `Model.objects`), a non-strict fall-through, and a queryset built under the actor
  but read in a `system_context()` block, which compiles as the block. Inside a
  subquery that passes, the library's own scope, the statement part Django builds
  for it (an `exclude()` across a relation) and its combination operands belong to
  that subquery's decision. The level itself may not combine a sliced queryset
  with `|` or `^`: Django selects such an operand by a subquery that only the
  level's own scope covers, which the capture drops, so its filters, ordering and
  slice would choose rows; it raises `PermissionDenied`. An unsliced `|`, `&` or
  `^` compiles as one set of conditions, checked as the level's own. A subquery
  the level only selects, annotates without filtering on, or orders by decides no
  rows and is not inspected. A to-one level's ordering is not
  refused: the capture drops it and each instance takes the one row its unique key
  names, so its order is not observable.
- **Matching.** Rows are matched to instances by the key read before delivery, so
  a reverse one-to-one or `to_field` level whose matching column a display row
  hides is still matched; a reverse one-to-one display row keeps that key hidden.
  On a forward one-to-one level each display row keeps Django's reverse cache, and
  a level Django has already read (one-to-one) is not read again.
- **Not delivered.** `GenericPrefetch` levels (generic foreign keys) are left as
  they are, as are levels without an actor, in a bypass, of a model that declares
  no display fields, with no instance naming a target, or with the setting off.

`rebac.E033` reports eligible descriptors replaced after preparation, including
generic and reverse one-to-one descriptors, without querying the database.

Native relation reads prefer the carrying traversal reader or actor pin to
ambient scope. Other actorless instances, including base-manager, hand-built,
copied and unpickled instances, resolve the ambient reader like related
managers. Sudo/system queryset rows carry a distinct loaded-under-bypass marker;
their native descendants retain that read decision even under an ambient actor.
That marker is stripped on serialization and does not bypass writes or checks.
Calling `instance.sudo()` on an actor-bound instance only bypasses operations
on that instance: related reads keep its reader and ignore `_rebac_sudo_reason`.

`allow`, reads with no resolved actor and bypassed native relation reads add no statements,
including no schema validation. With enforcement and an actor, schema
validation reuses the enclosing evaluator or schema operation's revision;
outside those scopes a warm policy costs one revision read. A reached model
with no field gates requires no admission query. Otherwise lazy access uses
the selected-instance redaction cost for one row; native prefetch batches the
same decision for each level and actor/mode, never once per row. The current
schema is validated rather than trusting a root instance's old revision.
These costs apply **per lazy access**: 100 fresh lazy loads of a gated target
can add 100 admissions and, outside a validated scope, 100 revision reads.
Loop-heavy code should use `select_related()`, `prefetch_related()` or Django's
`FETCH_PEERS` to batch loading and field admission. Generic prefetch batches
separately for each target model, as Django does for its data queries.

Unconstrained to-one joins created solely for instance loading (`ForeignObject`
and `ForeignKey(db_constraint=False)`) are promoted to LEFT joins at compilation,
including their descendants, for every RebacQuerySet mode and bypass. A join
already created by a clause or annotation keeps its original type; adding
`select_related()` cannot change that clause's answers. No promotion decision
is retained on the Query for clones to inherit. Dangling keys no
longer remove roots, and the loaded fields and associations are redacted as
usual. Unconstrained INNER joins that remain in the statement are clause
reads even when unused or masked. Explicit clauses and scalar projections
retain their field-read checks, so promotion does not authorize a lookup
across a denied key.

**Remaining loading limits.** Native to-one loaders still do not enforce the
related row's `read` permission. Unbound proxy targets and multi-table parent
instances built from a child's copied redacted values retain their existing
limitations. Hidden and absent reverse associations may have different query
counts; indistinguishable SQL timing/counts are not promised.

Selected SQL that was written by hand (`extra(select=...)`, `RawSQL`, a
function with a caller-supplied template) can read any column, so it cannot
be checked against a field gate. Under field read enforcement it is selected
under `sudo(reason=...)` / `system_context(...)` only: under an actor it is
refused on any model, for model instances as for projections. SQL that is
defined and not selected reads nothing and is not refused. One `extra()`
selection is Django's own and is not refused: a many-to-many prefetch selects
the through table's column that names the row its related objects belong to
(`_prefetch_related_val_<attname>`). It is recognised by what it is, not by
its name alone: a foreign key column of a model whose table the statement
joins, selected as Django writes it, under that column's name, and not a
gated field of the through model.
The guard attributes a column to a queryset's projection only when it is read
from that queryset's own row: directly, or through `OuterRef` from a nested
query. A column a nested query reads from its own tables belongs to that
query's scope decision, not the outer one: a bypass (`sudo` /
`system_context`) subquery may read it, and an actor-scoped subquery answers
for its own projection when it is resolved, so
`Subquery(Model.objects.with_actor(a).values("gated"))` still raises while an
`Exists` over a bypass queryset that filters on a gated column hands the outer
row only its boolean. It answers once for each decision: an embedded queryset
decided again by a later statement, for another actor, is checked again for
that actor where it is decided (when the statement compiles), and the check of
the earlier decision is not made for the later one.
The `NOT EXISTS` Django builds for an `exclude()` across a to-many relation
(`Query.split_exclude`) is not an embedded queryset: it is a correlated piece
of the outer statement, like the join a `filter()` across the same relation
adds, and it is not scoped on its own. A queryset the caller passes inside
that exclude (`rel__in=Model.objects...`) keeps its own scope.

A protected value can also be learned without selecting it: the database
applies a filter, an exclusion, a grouping and an ordering to the real value,
before redaction runs on the rows it returns, so the rows matched, their
number and their order reveal it, and `__lt` / `__gt` narrow it down. The
guard therefore also reads what a query filters, groups, orders and
deduplicates on: its `where` clause (`filter()`, `exclude()`, `get()`, the
conditions of a `FilteredRelation`, and the `NOT EXISTS` of an `exclude()`
across a to-many relation, which is part of the query as described above),
its explicit `GROUP BY`, its ordering as Django's compiler emits it
(`order_by()`, `latest()`, the model's default ordering when the query has
none, and an ordering by a relation, which is the related model's default
ordering), and `distinct(*fields)`, on the queryset's own model, on every
model it joins and in every operand of a set combination. Under `"redact"`,
`"omit"` or `"raise"`, a query that reads a protected column in any of these
is refused with `PermissionDenied`: on iteration, `get()`, `count()`,
`exists()`, `aggregate()` and `explain()`, and before a queryset `update()` or
`delete()` selects its rows. `count()` and `exists()` also check what the
query selects when its rows are distinct, grouped or combined, since the
count then depends on the values. The ordering counts as Django treats it: an
existence test and a delete drop it, an update keeps an explicit ordering
(MySQL emits it), a count and an aggregate keep it on a sliced or
`distinct(*fields)` query only, and a grouped query drops a model's default
ordering. `order_by()` with no arguments clears a default ordering.

The guard's ordering inspection resolves expressions on a copy without
preparing another permission scope or actor grant profile. Its compiler uses
Django's ordering rules but refuses SQL compilation, rendering and execution.
Compilers that produce a statement retain the scope-or-refuse rule above.
The inspection keeps the joins created while resolving ordering, distinct
fields and selected filtered relations. A live INNER join marked nullable by
Django or lacking a database constraint, and every live join on a multi-valued path,
is also a clause read:
it can remove or multiply
rows even when an annotation is masked or an alias is unused. Thus iteration,
count, aggregate and paginator counts apply the same rule to these joins.
A database-constrained non-null ForeignKey INNER join cannot remove or multiply
rows. Like a to-one LEFT OUTER join, it remains an instance projection when used only for loading;
an unused alias or masked annotation through it does not become a clause read.
An expression that actually reads its keys still obeys the clause/projection
rule, including conditions on a filtered join.
The library's scope and fence predicates are
removed before inspection and do not introduce user field reads.
An exclude's statement parts remain owned by their query even when that query
is itself correlated; external aliases do not identify a separate scope.
`explain()`, including `analyze=True`, inspects projections as well as clauses,
so the plan's actual row counts cannot disclose a refused distinct projection.

A CTE join's condition is one of the clauses the guard reads, like `where`:
a gated column in `cte.join(rows, ..., field=value)`, on the joined model or
across a relation, is refused as `filter(field=value)` is, in every consumer.
The join contributes no Django model fields to the guard's recognition of
ORM-generated prefetch keys. Its body still owns its actor scope and field-read
guards when that body compiles; joining it does not exempt a gated projection.

A queryset used as a subquery (`Subquery()`, `Exists()`, a lookup such as
`pk__in=queryset`) is checked for what it selects, filters, groups and orders
on, as resolved into the enclosing statement, with the actor its scope is
decided for by the statement that compiles it: its pinned actor (`scoped()`,
`with_actor()`), else the one in force there. A column of the
enclosing row it refers to (`OuterRef`) is the enclosing query's to answer
for. It is checked once for each decision: when the statement that holds it is
checked, sharing that check's schema read, if it sits in that statement's
clauses or selection and that statement decides it as it was decided; else when
it is compiled (an aggregate's expression, an update's value, a statement of a
model that is not a rebac resource, one decided again by that statement). A check
left to the compile is made where the subquery is rendered: one that Django leaves
out of the statement it sends (a count of a grouped projection drops an annotation
nothing groups on) reads nothing and is not made, where the same queryset built
fresh under that actor is checked, and refused, before it compiles. Its ordering
counts as Django compiles it: an `__in` lookup clears the ordering of an
unsliced query, and `Exists()` clears it always.

The decision is per query, not per row. An actor whose permission on the
field depends on the row is refused, even when every row the query returns
would show the field, and filters on it under `sudo(reason=...)` or on
another column. An actor whose permission holds on every row of the type is
not refused here or in a selection (`values("title")`), because no row hides
the value from it. Such a permission is one that holds at the empty id
(`grants_all()`) and has no exclusion, in its expression or in a permission
it names on the same type (an exclusion inside an arrow's target is
evaluated on that object): an administrator role reached through a constant
relation qualifies; `(owner + admin->member) - blocked` does not, since a
`blocked` tuple can take the field away from one row. The rule is
conservative: any such exclusion, even one whose right-hand side cannot
depend on the row, decides the field row by row.

To filter, order, group or select on a gated field otherwise, use
`queryset.readable("title")`: the column on rows where the queryset's actor
holds `read__title` and `NULL` elsewhere, which is the value redaction shows
(a conditional permission counts as not held, as redaction treats it by
default). The guards accept it for that actor in a clause or a selection of
a query of the same model and resource type
(`alias(t=qs.readable("title")).filter(t__startswith="a")`,
`order_by(qs.readable("title"))`, `values(t=qs.readable("title"))`). In a
query of another actor it counts as the column and is refused; in a query of
another model, a proxy with its own type, or a multi-table parent or child,
resolving it raises `ValueError`. The guards trust it as built: its cases
are rebuilt from its model, field and actor when it is first resolved. It
names a concrete field of the queryset's own model that is not a relation
and is gated by the model's own type; under a bypass, or for a field the
type does not gate, it is the column.

Hand-written SQL in a filter or an ordering (`extra(where=...,
order_by=...)`, `RawSQL`) is refused under an actor on any model, as it is in
a selection.

These guards inspect Django column expressions. Outside that boundary remain:
a custom expression whose class carries its own SQL template;
`.for_write()` and `on_field_deny("allow")`, which keep their explicit bypass
of field redaction, also as a subquery, where they let the enclosing query
filter on what they select; and a subquery over a model's `_base_manager`,
which is unscoped like every read through that manager and, unlike `sudo`,
writes no audit row. Two cases are pinned as expected failures for proposal
0013, which reads the statement's own query. A set combination whose root is
not a rebac queryset does not apply the scope of a rebac operand at all, rows
or fields: Django compiles the operands itself. And a column read through a
join is protected by the model that owns the column, so a protected field
that a joined multi-table child inherits from its parent's table
(`values("child__name")`) is returned: the guard does not know which model
the join came through.

The engine computes visibility per row, not with a blanket `.defer()`. The
materialisation pass calls the backend's `held_many()` with the fetched rows'
ids and every declared `read__<field>` action. Fields whose gates are one
unmodified permission expression share its decision; distinct expressions are
decided separately, each by one statement per chunk of candidate ids, plus
an exact type read for generic backings as described above. A page with a
generic field gate pays once per chunk, regardless of its number of type
vectors. A row whose resource id is not in a
field's held set has that field redacted. This preserves cases where Alice may
read `title` on her own row but not on Bob's row in the same queryset.

An ambient `PermissionEvaluator` memoises these answers in the same held-decision
cache used by joined-row admission, keyed by backend, schema and relationship
generation, actor, model, resource type, action, database alias and one candidate
id. Allowed and denied ids are kept; only undecided ids are batched, with actions
having the same undecided ids asked together so equal permission expressions
still share a statement. Each action/id decision consumes one LRU entry, bounded
by `REBAC_EVALUATOR_CACHE_SIZE`; `visibility_entries` and `visibility_ids` in
`stats()` both count those decisions. A batch larger than the budget bypasses
reuse and retention. `invalidate()` clears the cache. Eligibility is the check
cache's: by default, a live field- or attribute-backed type, an expiring relation and an
uncovered transaction (including `ATOMIC_REQUESTS` and test transactions) decide
afresh, and so does any caveat in the schema. A valid `read_snapshot()` is the
transaction exception; library writes break its standing. The explicit
`REBAC_EVALUATOR_SCOPE_REUSE` opt-in extends live-backed and transaction eligibility
under the same rollback and write-invalidation rules as checks. Override deadlines
refresh the schema generation, and schema-read failures propagate. An evaluator is not
a single consistent read: an eligible field answer can survive a tuple write
REBAC does not own until invalidation or scope exit.

Projection querysets that would return gated fields directly, such as
`.values("salary")`, `.values_list("salary", flat=True)`, or bare `.values()`,
fail closed under `"redact"` / `"omit"` / `"raise"`, unless the actor's
permission on the field holds on every row of the type (see above). The safe
options are to materialise model instances and let the field-visibility pass
run, or project only fields that have no declared `read__<field>` gate.

Single-instance callers can use `instance.with_actor(actor).denied_read_fields()`
for a pure decision or `instance.redacted(mode="redact")` for an eager in-place
projection. The instance path goes through `check_access("read__<field>")`, so
caveat context can be supplied. Bulk materialisation has no per-row caveat
context and therefore treats `CONDITIONAL_PERMISSION` as denied by default;
`REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL = False` flips conditional fields
to visible.

On root rows and guarded loaded instances, redacted fields are fail-closed on writes.
If a caller explicitly saves a
redacted field via `save(update_fields=[...])`, the save_base owner raises
`PermissionDenied`. A full `save()` on a redacted instance rewrites
`update_fields` to exclude redacted fields, preventing a display-time `None`
from overwriting the stored value.
Native reached instances preserve the older ambient write/check resolution.
Their unassigned redacted fields are excluded from every save, including an
explicit `update_fields` list, and from `full_clean()` field validation. An
explicit assignment after loading, including an assignment of `None`, makes
that field writable by the ordinary row and field write gates. It is never
silently dropped. A system/instance bypass may write it; a reader's traversal
marker alone authorizes no write. The loaded-value/assignment bookkeeping
stores no hidden value and leaves root-row behavior unchanged.
Write expressions may use a gated source column only after its `read__<field>`
check succeeds. A subquery whose base model or a joined model declares gated
fields is refused in both instance saves and bulk updates: SQL can read rows
and aliases beyond the destination row, so a destination-row check cannot
establish source access.
`refresh_from_db()` preserves fields already redacted on that instance, even
when the refresh explicitly names one of them; refresh never reveals a hidden
database value through Django's unscoped base manager. Two refreshes have no
such decision behind them, and under an actor are decided where they read: a
refresh from a database that holds other data than the row's (`using=`, or a
`from_queryset` of the caller's, which is given no hint of the instance and
with no router reads the default database), and the first read of a row built
by hand (`Model(pk=…).refresh_from_db()`). The row must be readable there, and
the fields hidden there are hidden as well. A database holds the row's own
data when the router writes rows read there where it writes this one, as a
primary and its replicas; a refresh between those, and one the router places
for the instance, is not decided again. Django refreshes by
primary key, so the row asked about is the one stored under that key: where
`Meta.rebac_id_attr` names another column, one statement reads the identity
stored there first, and a refresh of some fields loads it with them. After a
refresh from another database the values it loaded are the row's loaded
values; a field it did not load counts as changed at the next save.

When the goal is to load a row *in order to mutate it* (resolve an
update/delete target, then write a different column), redaction would hide
columns the writer legitimately needs. `.for_write()` is the named shorthand
for `.on_field_deny("allow")` that turns field-read redaction off for that
queryset while leaving actor row scope intact — the row must still be one the
actor may access, but every column is materialised. It does not grant any
write permission; save/delete owner checks and collector child gates still run.

---

## Middleware

```python
class ActorMiddleware:
    """
    Starts anonymous with no sudo; resolves ordinary Django views at process_view.
    DRF's permission hook resolves its authenticated request. RebacManager uses
    the resulting ContextVar when no explicit .with_actor()/.sudo() is set.
    """
```

Add to `MIDDLEWARE` after the middleware named by
`REBAC_AUTHENTICATION_MIDDLEWARE`:

```python
MIDDLEWARE = [
    # ...
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "rebac.middleware.ActorMiddleware",
    # ...
]
```

The context variable is exposed as `current_actor()` in sync and async Django
views. Actor resolution waits until `process_view`, when Django has resolved the
URL. Ordinary Django views then use the configured resolver and own-subject
superuser rule. DRF views start anonymous, without consulting session identity or
entering session sudo; their permission hook installs the authenticated DRF
identity (see [DRF](#drf)). Once installed, the identity persists through
rendering, response middleware and exception handling; the middleware resets
the actor and sudo when its response path finishes. From middleware entry until `process_view`, the actor is anonymous
and sudo is cleared, including inherited ambient authority. Inner middleware and
`handler404`/`handler500` before view resolution use anonymous policy in both
strict and non-strict mode. Middleware outside `ActorMiddleware` must provide
its own actor when reading protected rows.

When `REBAC_ENABLED=False`, the same request entry and view boundaries still
resolve and install identity, including DRF's post-authentication permission
hook. Unintegrated DRF views remain anonymous. Reads and permission gates stay
unrestricted, and the filter backend adds no scope. Automatic superuser sudo
is unnecessary and is not entered, so identity resolution emits no bypass audit.
Fresh evaluator and Zookie scopes isolate each request and restore any outer
state on exit, including exceptions and cancellation. These scopes do no database
work at entry; Zookie header/session transport is skipped while enforcement is off.

The superuser request bypass applies only when the configured actor resolver
returns that active superuser's own subject. A resolver returning an agent,
grant, API key, or no actor keeps normal permission scoping even when
`request.user` is a superuser.

## Per-request evaluator + Zookie freshness

`ActorMiddleware` brackets each request with TWO additional scopes alongside
the actor ContextVar: an evaluator scope (per-request permission check cache)
and a Zookie scope (write-then-read freshness propagation).

### `PermissionEvaluator` — per-request check cache

```python
from rebac import current_evaluator, evaluator_scope, PermissionEvaluator

with evaluator_scope() as evaluator:
    # First call hits the backend; subsequent calls with the same
    # (subject, action, resource, context) tuple come from the LRU cache.
    evaluator.check(backend(), subject=u, action="read", resource=ObjectRef("blog/post", "1"))
    evaluator.check(backend(), subject=u, action="read", resource=ObjectRef("blog/post", "1"))
    # → 1 backend call total
```

Bounded by `REBAC_EVALUATOR_CACHE_SIZE` (default `10_000`) using `OrderedDict`
Bounded check-cache eviction. Conditional results
(`CONDITIONAL_PERMISSION(missing=[...])`) are NOT cached — the missing caveat
params are part of the answer and the next call may supply them. Per-call
explicit `consistency` / `at_zookie` also bypass the cache.

Cache keys include backend instance identity, including reentrant checks through
different backends. Context keys preserve scalar types (`True`, `1`, and `1.0` differ).
Complex context values bypass caching, including nested dictionaries and lists.

By default, LocalBackend declines caching inside a transaction, when the schema declares
expiring relationships, or for a resource type some decision of which reads a
model column (`live_backed_resource_types`, see
[Schema introspection](#schema-introspection)): a type whose policy follows an
arrow or a subject set to a field-, attribute- or filtered constant-backed
relation. Other types remain cacheable, including those that admit as a direct
subject a type with such a relation.
Override deadlines refresh the composed schema and its decision generation.
Eligible cache hits cost zero queries, including no revision SELECT per lookup.
Backend relationship writes and the `post_delete` cascade
(`mark_relationships_changed()`) invalidate decision generations across local
backend instances in this process, including evaluators suspended by a nested
scope.

`REBAC_EVALUATOR_SCOPE_REUSE` opts into the live-backed and transaction exceptions
described under [Switchable read mechanisms](#switchable-read-mechanisms). The
default remains unchanged. The opt-in is inactive outside an evaluator scope;
it does not make direct backend checks a request cache. Context-free public
`held`/`held_many` use the evaluator's existing held-decision owner when enabled.

The evaluator also remembers, per actor, database alias and statement of a
permission's constant arms, whether the actor holds each (see
[Inline permission scopes](#inline-permission-scopes)). The answer only
chooses which statement a read runs. It is used as kept only under these
rules: when the decision cache may keep a decision about every type the arms
name and the call states no explicit `consistency` or `at_zookie`; elsewhere
a `True` is decided again and a `False` selects the statement with every arm.
`invalidate()` forgets it, a tuple write through the library changes its key,
and `stats()` reports it as `constant_witness_entries`.

With `REBAC_CONSTANT_ARM_REACH`, the evaluator also keeps fixed-target
Boolean answers in this bounded witness cache, with separate reach retention
metadata. Equivalent probes share SQL and raw answers without changing own
or inherited reuse rules. Reach follows the profile's generation and
uncommitted-write checks, with live-backed targets fresh-only; explicit
freshness re-probes, and `invalidate()` or a new scope forgets the answers.
Neither an uncovered transaction nor tuple expiry alone prevents reuse.
These answers choose only granting negative folds. A prepared `_Scope` keeps
its map even after invalidation; it can miss new grants but cannot add rows.
`stats()` counts shared entries under `constant_witness_entries`.

The old `accessible_cached`, `enable_accessible_cache`, and
`disable_accessible_cache` helpers were removed in 0.5. Use
`current_evaluator()` / `evaluator_scope()` directly.

### Zookie freshness — closes the write-then-read window

Every backend write returns a `Zookie`; `write_relationships` /
`delete_relationships` record it in the ambient `_current_zookie` ContextVar
automatically. The default consistency for subsequent reads in the same
scope auto-upgrades to `Consistency.AT_LEAST_AS_FRESH(zookie)`.

```python
from rebac import write_relationships, current_zookie, zookie_scope

with zookie_scope():
    write_relationships([...])     # → records Zookie
    # Subsequent LocalBackend reads in scope see post-write state:
    # LocalBackend reads the current database state, including writes
    # newer than the token. The token is a freshness floor, not a cutoff.
    accessible(subject=u, action="read", resource_type="blog/post")
```

LocalBackend's write witness is the existing `Relationship.written_at_xid`
column; `Zookie.token = str(<xid>)`. Reads use the current state visible through
the application's Django database connection and transaction isolation. A token
never filters out newer relationships: doing so could hide a newly added deny
edge. LocalBackend has no historical relationship versions and rejects
`Consistency.AT_EXACT_SNAPSHOT`; applications requiring historical snapshots
need a backend that implements them. Database routing and transaction isolation
must make the required writes visible on the reading connection.
The returned token is at least the highest xid allocated by any tuple write
nested in the call. A read in the same transaction sees a nested tuple write
as soon as it returns, because the statement reads the tuple table itself and
the evaluator keeps no decision inside a transaction by default; opt-in scope
reuse invalidates on every library relationship write.
An ambient LocalBackend token only advances; a later outer
helper cannot replace a nested helper's higher token with a lower one.
Backends validate `Zookie.backend` matches their
own `kind` and raise on mismatch — a SpiceDB token handed to LocalBackend
would be interpreted as a numeric xid with garbage semantics.

**Cross-request transport** for SPA / JWT consumers is opt-in via
`REBAC_ZOOKIE_TRANSPORT`:

| Value | Behavior | Use when |
|---|---|---|
| `"none"` (default) | Single-request scope only. | Server-side rendering, internal RPC. |
| `"header"` | Request reads `X-Rebac-Zookie`; response writes it back. | SPA / mobile / JWT clients — both sides stateless. |
| `"session"` | Persists into `request.session[_rebac_zookie]`. | Server-rendered sessions where `django.contrib.sessions` is already in play. System check `rebac.W006` fires if contrib.sessions is missing. |

### GraphQL + WebSocket adapter (`rebac.graphql.strawberry`)

Behind the `[strawberry]` extra: `pip install django-zed-rebac[strawberry]`.

```python
import strawberry
from rebac.graphql.strawberry import RebacExtension, RebacChannelsConsumerMixin

schema = strawberry.Schema(
    query=Query,
    mutation=Mutation,
    subscription=Subscription,
    extensions=[RebacExtension],
)
```

`RebacExtension` opens evaluator + Zookie scopes per GraphQL **operation**.
Strawberry keeps its operation hook open throughout a subscription, so the
extension clears the shared evaluator and resets the ambient Zookie in its
per-result `get_results` hook. Permission decisions are retained only within
one emission; the next tick rechecks the backend after a revocation.

For HTTP GraphQL, the operation inherits the middleware's incoming Zookie and
propagates a resolver's recorded write token back to the enclosing scope. The
middleware can then send that token through the configured response header
or session transport.

The extension also mirrors `current_evaluator()` and `current_zookie()`
onto `info.context.rebac_evaluator` / `.rebac_zookie` for resolvers that
prefer explicit DI over the ambient ContextVar. Mirror is best-effort —
read-only context types silently skip without crashing.

For WS subscriptions, compose `RebacChannelsConsumerMixin` with an async
consumer base such as Strawberry's `GraphQLWSConsumer`. Synchronous Channels
consumers are unsupported because they do not await the mixin's connection hooks:

```python
from strawberry.channels import GraphQLWSConsumer
from rebac.graphql.strawberry import RebacChannelsConsumerMixin

class GraphQLConsumer(RebacChannelsConsumerMixin, GraphQLWSConsumer):
    pass
```

Subscription invariants:
- **Actor**: connection-scoped (resolved at handshake from `scope["user"]`).
- **Evaluator**: per-emission. Revoked grants take effect at next tick.
- **Zookie**: per-emission. Naturally aligns with the write-driven nature
  of subscriptions — the change that initiated the emission carries its
  Zookie within the emission's scope.

For non-request contexts (Celery, cron, management commands), use `with sudo(reason=...)` or set the actor explicitly via `.with_actor(actor)` / `.as_user(user)` / `.as_agent(agent, on_behalf_of=user)`.

### Strawberry-Django optimizer (`rebac.graphql.strawberry_django`)

Behind the `[strawberry-django]` extra:
`pip install django-zed-rebac[strawberry-django]`.

```python
import strawberry
from rebac.graphql.strawberry import RebacExtension
from rebac.graphql.strawberry_django import RebacDjangoOptimizerExtension

schema = strawberry.Schema(
    query=Query,
    extensions=[RebacExtension, RebacDjangoOptimizerExtension],
)
```

`RebacDjangoOptimizerExtension` targets `strawberry-graphql-django`'s
`DjangoOptimizerExtension` surface while preserving REBAC invariants:

- Root querysets inherit `current_actor()` when a resolver did not already call
  `.with_actor(...)`, `.as_user(...)`, `.as_agent(...)`, or `.sudo(...)`.
- To-one relation paths keep `select_related`; selected REBAC-bound related rows
  are batch-checked before serialization. A denied joined row raises
  `PermissionDenied`.
- To-many / reverse relation paths use actor-scoped `Prefetch` querysets for
  protected targets, using `_default_manager` and never `_base_manager`.
- Optimized `.only(...)` selections keep each REBAC-bound model's configured
  `Meta.rebac_id_attr`, so row and field gates can resolve resource ids without
  lazy-loading them later.

Outside Strawberry-Django, use `rebac_select_related()` and
`rebac_prefetch_related()` directly on `RebacQuerySet`.

---

## Surface integrations

### DRF

Install `ActorMiddleware` after authentication middleware and put either
`RebacPermission` or `RebacIdentity` in the view's permission classes.
`RebacPermission` installs the actor and performs action/object checks;
`RebacIdentity` always allows admission and only installs identity, for applications
whose permissions are implemented elsewhere. A global default also covers views
without explicit permission classes:

```python
REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": ["rebac.drf.RebacIdentity"],
}

class PostViewSet(viewsets.ModelViewSet):
    queryset           = Post.objects.all()
    serializer_class   = PostSerializer
    permission_classes = [RebacPermission]
    filter_backends    = [RebacFilterBackend]
```

Requests start anonymous with no sudo at middleware entry. At `process_view`,
the middleware recognizes DRF callbacks by `cls` or `view_class` (`APIView`,
viewsets and `@api_view`), following `__wrapped__` chains, bound methods
(`__func__`), partials (`func`) and directly referenced DRF callbacks or classes.
It installs the anonymous actor with no sudo for those callbacks. This covers custom `dispatch` code before `super()`, authentication and
other pre-permission work, even with `REBAC_STRICT_MODE=False`. It never enters
sudo for an unrelated session superuser and emits no such bypass audit. A view
whose permission classes include neither integration remains anonymous even if
DRF authenticated a user. Startup warning `rebac.W018` lists those URLs; it does
not refuse any view. The warning inspects declared classes and `as_view` kwargs;
applications choosing permissions dynamically must ensure their identity hook
runs. Put the identity class first if later permission classes read protected
rows. `RebacFilterBackend` scopes to the installed DRF identity; it does not install
one. Composed permissions are checked on every admitted branch: an AND can
contain either identity class; an OR must include identity on both branches.
DRF's unmodified `APIRootView` needs no identity warning, and format-suffix
aliases of the same callback produce only one warning.

Ordinary Django views, including stock admin pages, bound methods, partials,
callable objects and functions declaring `*args`/`**kwargs`, retain the configured
resolver's identity and own-subject superuser bypass at `process_view`. A
callable's signature alone does not identify it as DRF. Classification follows
wrapper metadata and the view's own direct closure/global references, including
callbacks named directly on an imported module. It does not inspect the bodies
of referenced helpers: a helper merely naming an `APIView` class does not turn
an ordinary view into DRF. Unreadable closure cells, builtins and C functions
are ignored; classification never executes the view or consumer-defined metadata
descriptors. Native Python slots can carry wrapper metadata.
Checks and middleware share a cache keyed by callback identity, weakly held
where possible (callbacks that cannot be weakly referenced are held for the
process lifetime).
Repeated requests do not traverse the callback again. Treat callback metadata
as fixed once inspected; replace the callback when changing its boundary.

Preserve callback metadata with `functools.wraps`, or expose the DRF target's
`cls` or `view_class`. Static detection cannot see every forwarding pattern:
a view calling a DRF callback through an arbitrary object's attribute or a dict,
through a helper's body, or selecting its target dynamically may appear to be
ordinary Django. In that case its pre-permission work runs with the resolved
Django identity, including
an applicable session superuser bypass, and W018 cannot warn about the hidden
target. Such applications must expose their DRF target's metadata and install
an identity permission; the middleware cannot infer future control flow.

After authentication, the permission hook calls the configured
`REBAC_ACTOR_RESOLVER` with the **DRF request**, once per request. A declined
resolver installs the anonymous actor. Async resolvers are supported through
`async_to_sync` in DRF's synchronous thread, including under ASGI. API keys,
agent grants and `chain_resolvers` retain their declared scope. Only a resolver
returning the authenticated active superuser's own subject may enter the
middleware's superuser bypass (audited with `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`); explicit queryset actors remain scoped.

**Custom resolver warning:** DRF views can be CSRF-exempt. A resolver that reads
session or cookie state instead of DRF's authenticated `request.user` can re-open
the session identity vulnerability. The default resolver reads the DRF identity.

The actor remains installed until `ActorMiddleware` returns, including lazy
`Response.data` access in template-response middleware, rendering, cache writes,
inner response middleware and `handler500`. Django/asgiref context propagation
preserves it when a synchronous DRF view runs under ASGI. The middleware restores
the enclosing actor and sudo even on exceptions. Nothing is attached to response
objects or patched onto DRF classes. `cache_page`, site cache, overridden view
methods, `FileResponse` and `StreamingHttpResponse` remain supported by their
native Django/DRF behavior. Applications must configure cache keys appropriately
for their authentication and authorization policy.

Streaming consumption **after the middleware returns** has no request actor.
Use explicitly scoped querysets (`.with_actor(actor).iterator()`), or an explicit
`actor_context` inside the iterator for protected work at that time. Arbitrary
late generators do not inherit request sudo. Directly calling `as_view()` without
`ActorMiddleware` does not establish a request lifetime: supply `actor_context`
yourself for ambient ORM work. Explicit permission decisions still resolve the
DRF request. No library check refuses custom or asynchronous views; the installed
DRF version determines which handlers it supports.

Default action map: `list/retrieve/metadata→read`, `create→create`,
`update/partial_update→write`, `destroy→delete`. A view's `rebac_action_map`
extends or overrides the permission class's map. Custom viewset actions must
be mapped explicitly; an unmapped action is denied. For API views without a
viewset action, HTTP methods map as `GET/HEAD/OPTIONS→read`, `POST→create`,
`PUT/PATCH→write`, `DELETE→delete`. Unknown methods are denied unless the
action map explicitly maps the lowercase method name.

Create admission requires a resolved actor and defers candidate authorization to the model save gate (`check_new`); a save denial is an HTTP 403. A user who owns only an empty authorized parent can create its first child. A POST on a non-viewset `APIView` that saves no gated model has no library create gate; the application must authorize that operation explicitly.

Read admission requires a resolved actor, but does not require any accessible
row at the model level. `RebacFilterBackend` applies row scoping and
`has_object_permission` gates a concrete detail object: a list with no
accessible rows returns `[]`, as required by the CRUD enforcement matrix.
An object declaring a REBAC resource type through model metadata,
`@rebac_resource`, or `RebacObjectMeta` is denied if its concrete identity
cannot be resolved (including missing, empty, unsaved, and redacted IDs). An object
without a REBAC resource type remains outside this permission class's object
gate and is allowed after actor and action admission.

### Celery

Automatic Celery propagation is planned; `rebac.celery` and its signal handlers
are not shipped. Pass the authenticated actor reference through your trusted
task producer and restore it explicitly in the worker:

```python
from rebac import SubjectRef, actor_context

@shared_task
def email_user_their_drafts(actor_subject: str):
    with actor_context(SubjectRef.parse(actor_subject)):
        drafts = Post.objects.filter(status="draft")
        send_email(drafts)
```

This explicit scope works in both worker and eager execution. Unscoped worker
queries raise `MissingActorError` under the default strict mode.

### MCP

```python
from mcp.server.fastmcp import Context, CurrentContext
from rebac.mcp import rebac_mcp_tool

@mcp.tool
@rebac_mcp_tool(resource_type="blog/post", action="write", id_arg="post_id")
async def edit_post(post_id: str, body: str, ctx: Context = CurrentContext()) -> dict:
    ...
```

`rebac_mcp_tool` uses the authenticated transport's ambient `current_actor()`
first. The default `REBAC_MCP_ACTOR_RESOLVER` declines (`None`): client `_meta`
never supplies an identity. With no authenticated ambient actor (including anonymous ambient context), a configured resolver may supply
one. Deployers that overwrite metadata with a verified identity server-side may
explicitly set `REBAC_MCP_ACTOR_RESOLVER = "rebac.mcp.metadata_actor_resolver"`;
it reads `ctx.request_context.meta["actor_subject"]` and declines missing or
malformed values. Even that opt-in cannot override an authenticated ambient transport actor.
When the resolver declines, an anonymous ambient actor is retained, allowing
tools whose policy admits anonymous callers. No ambient or resolved actor raises `NoActorDenied` (both `PermissionDenied` and `NoActorError`).
The permission is checked before the body runs inside `actor_context`. Streaming
tools scope every advancement and cleanup and restore the consumer's actor before
yielding. `action="create"` uses `check_new`. Authentication remains the transport's
responsibility.

Caller-supplied empty resource IDs and relationship target IDs are denied;
the backend's empty ID has a separate, internal model-level meaning. For a
model-backed resource, an `id_arg` must be canonical under that model's
identity codec before the permission check.

### GraphQL (graphene / strawberry)

```python
@rebac_resource(type="blog/post", id_attr="pk")
@strawberry.type
class PostType:
    @strawberry.field
    @require_permission("read")
    def body(self, info) -> str: ...
```

### Plain Python entities

```python
@rebac_resource(type="storage/s3_prefix", id_attr="prefix")
class S3Prefix:
    def __init__(self, prefix: str):
        self.prefix = prefix

# Manual check elsewhere:
from rebac import backend, ObjectRef
backend().check_access(
    subject = to_subject_ref(user),
    action  = "read",
    resource = ObjectRef("storage/s3_prefix", prefix),
)
```

The `@rebac_resource` decorator registers the type with the schema validator (the build emits `definition storage/s3_prefix {}` so other models can declare relationships pointing at it).

---

## Granular reusable parts

`django-zed-rebac` is built on small, composable primitives. Projects that need a piece — but not the whole `RebacMixin` — can wire them directly:

| Part | What you import | When to use |
|---|---|---|
| `LocalBackend` | `from rebac import LocalBackend, ObjectRef, SubjectRef` | You want REBAC checks in code without touching ORM. |
| `RebacManager` standalone | `Model.objects = RebacManager.from_queryset(RebacQuerySet)()` | Drop scoping into a model without the metaclass. |
| `check_access(subject, action, resource)` | `from rebac import backend; backend().check_access(...)` | Imperative checks anywhere. |
| `@require_permission` decorator | `from rebac import require_permission` | Gate methods on plain Python classes (not just models). |
| `current_actor()` ContextVar | `from rebac import current_actor` | Read the active actor inside any code path. |
| `with actor_context(actor):` | `from rebac import actor_context` | Block-scoped actor for non-queryset code (manual `check_access` calls inside the block). |
| `with sudo(reason=...)` | `from rebac import sudo` | Block-scoped bypass for request-path elevation; logged. Gated by `REBAC_ALLOW_SUDO`. |
| `with system_context(reason=...)` | `from rebac import system_context` | Block-scoped bypass for framework-owned jobs (migrations, fixture seeders, cron, asset loaders). Logged. **Not** gated by `REBAC_ALLOW_SUDO` — strict tenants that have turned `sudo()` off still need this path. |
| `parse_zed(text)` | `from rebac.schema import parse_zed` | Tooling: round-trip `permissions.zed` to AST. |
| `to_subject_ref(actor)` | `from rebac import to_subject_ref` | Convert a registered actor to its canonical subject reference. |

---

## Management commands

Single namespace `rebac` with subcommands. Destructive overwrite is explicit.

```bash
python manage.py rebac sync                       # idempotent; applies changed declarations, keeps admin edits
python manage.py rebac sync --check               # CI gate; no writes; non-zero on drift
python manage.py rebac sync --force-overwrite     # destructive; overwrites admin edits, deletes stale rows
                                                       # requires --yes for non-interactive
python manage.py rebac sync --force-overwrite --package=blog
python manage.py rebac sync --prune-stale --yes    # retire stale package-owned policy
python manage.py rebac sync --prune-stale --check  # read-only retirement/drift gate

python manage.py rebac check                      # doctor: refuses the sources sync would refuse before writing; no writes
python manage.py rebac build-zed                  # emit effective.zed for SpiceDB
python manage.py rebac explain blog/post.read     # print compiled expression
python manage.py rebac scope-sizes --reader auth/user:42 --output sizes.jsonl
python manage.py rebac sweep --model blog.Post --reader auth/user:42 --candidate REBAC_ROW_SCOPE=true --seed 17 --output sweep.json
python manage.py rebac grant storage/role:viewer auth/user:42  # idempotent member grant; --caveat NAME --caveat-context JSON
python manage.py rebac revoke storage/role:viewer auth/user:42 # print identity deletion count; --strict fails on 0 (--caveat is deprecated)
python manage.py rebac relationships --resource storage/role:viewer # tuple listing; --subject TYPE:ID[#rel] --relation NAME --limit N
python manage.py rebac unset-ids                  # rows and principals whose id is unset; --check fails if any
python manage.py rebac lineage --check
python manage.py rebac lineage storage/folder --binding='{"parent":"parent","path":"path","scope":["drive"],"width":12}' --check
```

`rebac sweep` runs the [paired read sweep](#paired-read-sweep) against the
current settings. Repeat `--model app.Model` (default all stored models with a
resource type), `--reader TYPE:ID[#relation]` and `--candidate NAME=value`
as needed. Values are JSON or bare strings. Both sides must enforce permissions
and differ in at least one effective setting. A configuration refusal leaves
the output path untouched. Once the sweep runs, the command prints a summary,
writes the JSON report even on a mismatch and exits nonzero for an incomplete,
erroring or unequal sweep. With `DEBUG` off it requires
`--i-know-this-resets-kept-statements`.

`rebac lineage` checks every declared lineage, or the types named, using the
same data predicate as writes. `--binding` accepts the declaration JSON before
adoption. It reads primary-key batches (`--batch-size`) joined to their parents
and reports violations of the shared row predicate by type. Empty paths satisfy
the rule. `--check` exits nonzero on any violation even if `--limit=0` hides the
individual rows. No data is repaired.

`rebac explain` renders the effective permission expression after active
`SchemaOverride` rows have been composed with the baseline.

`sync` writes the stored schema rows and publishes a policy revision.
Ordinary reads evaluate permissions directly from application rows.
With the proposed anchors, run `rebac check-anchors --withdraw` on each
affected database **before** changing declarations, loading raw data,
importing outside the application's write path, repairing data or rolling
back writers. This includes raw SQL, historical-model migrations, `loaddata`
and bulk writes that bypass anchor maintenance. Protect the rebuild, independent
verification and publication against concurrent writes. Run `check-anchors`
after `migrate` on hosts enabling anchors.

[Proposal 0030](./proposals/0030-row-scope-through-keys.md) proposes extending
the sweep and adding a command to verify anchors.

- `python manage.py rebac sweep` compares live keys with the compiled control
  on unchanged data with valid anchors, cold and warm, interleaving readers
  and modes. It compares id multisets, distinct ids, independent counts and
  each API's own results, reporting arms, dispatches and fallback reasons
  for every comparison.
- `python manage.py rebac check-anchors` verifies the original pointer chains
  independently of any rebuild. It reports drift, cycles, dangling targets,
  bad pairs, null drift and undeclared parent types. `--rebuild` processes
  resumable key batches, parents first. `--publish` requires clean verification
  in that invocation and rechecks declarations against the policy revision
  it publishes under the policy write lock. A changed input requires fresh
  verification. The record holds digests of all declarations and of the
  effective policy content on that database. `--withdraw` removes the record.
  Both operations advance the generation atomically, closing old kept and
  prepared statements. The generation UUID fences statements. An unchanged
  `sync` can rotate it while preserving readiness. A mismatch of either digest
  triggers withdrawal on `sync` or `migrate`. Manual schemas use unanchored
  lookups. A library predating anchors cannot withdraw readiness. See the
  [rollback limit](./proposals/0030-row-scope-through-keys.md#verification-and-readiness).

`grant` and `revoke` route `<namespace>/role` containers through `rebac.roles`
and other containers through `rebac.memberships`. Both keep the helpers' ambient
actor, audit and Zookie behavior. `--caveat-context` requires a non-empty
`--caveat` name. Listing reads the active relationship model,
ordered by the canonical tuple key; supplied filters are exact (including an
empty subject relation), omitted filters match all rows. An omitted limit lists
all rows; zero lists none and negative limits are errors. Reference parse errors
fail with a command error. Grant/revoke reject types absent from the loaded schema;
listing accepts them so orphaned tuples remain inspectable after schema changes.

`unset-ids --noncanonical` additionally scans stored relationship resource and subject IDs against the mapped model identity codec, using the relationship write alias. It skips wildcard subjects and unknown non-model types, reports unsupported mapped identity fields as not examined, and uses the same `--check` exit codes. It does not rewrite IDs: inspect the reported exact tuples and restore intended grants explicitly.

`unset-ids` lists, read only, what an unset id leaves behind: each relationship
row whose resource or subject id is `""` or the text `"None"`, with which id it
is, in the listing's order, and each user, group and `@rebac_subject` model row
whose identity attribute is `None`, `""` or `"None"`, by model label and primary
key. A wildcard subject (`*`) is not an unset id. A write refuses an empty id,
and `"None"` is what earlier versions wrote for an unset one (see [Django model
validation and stored identity
references](#django-model-validation-and-stored-identity-references)); a direct
write to the relationship models stores either. A principal whose identity is
the text `"None"` holds every row stored under it, so it is listed too. It runs
without the system checks, since it is what an operator runs while an upgrade's
check errors stand. What it cannot examine it names on standard error, with how
to examine it: an identity attribute that is not a stored field (a property, a
dotted path), and a setting it needs that has no safe reading. When it lists a
row it says on standard error how to remove one: by its exact stored values with
`rebac.relationships.delete_relationship()`, `""` and `"None"` included, never
with a `RelationshipFilter` that has an empty field, which matches every value.
`--check` exits 1 when anything is listed, and 3 when nothing is listed but
something could not be examined. Without the relationship table (migrations not
run) it says so and exits 4, with or without `--check`.

The `write-schema`, `gc-expired`, `retype-relationships`, `build-zed --check`,
and `sync --target` interfaces are planned and not implemented. Use
`sync --check` and compare generated build artifacts for current CI gates.

### `sync` lifecycle

Default mode. Idempotent. Respects `no_update`:

```
For each AppConfig that declares rebac_schema:
  1. Locate the .zed file.
  2. Parse and validate against the schema language.
  3. Read the package's schema rows and PackageManagedRecords once. For each
     definition / relation / permission / caveat, decide from them; the
     package's new and changed rows and records are then written in bulk, so
     the statements a sync issues do not grow with the rows it writes (a
     backend that returns no inserted keys reads them back once per table):
     a. Compute content_hash of the fragment.
     b. Look up PackageManagedRecord by (package, external_id).
     c. If not found → create Schema* row + PackageManagedRecord. (Fresh install.)
     d. If found and the row holds the fragment → no-op.
     e. If found and the row still holds what the last sync wrote (the
        record's content_hash) → the declaration changed: update the row,
        refresh the record and report `~ updated: <id> (declaration changed)`.
     f. If found, the row differs from what the last sync wrote and
        no_update=True → admin-edited: keep the row and report
        `! drift: <id> (admin-edited; --force-overwrite to apply)`.
        --force-overwrite updates it as in e.
     g. If found and no_update=False → update + bump last_synced_at, edited
        or not.
  4. Prune the relations and permissions of a declared definition that the
     source no longer declares, deciding each the same way: a managed row
     that still holds what the last sync wrote is deleted with its record
     (`- pruned: …`). It is kept and reported as drift instead while a kept
     permission of its definition (an admin edit sync keeps, or a stale
     permission kept itself) names it, and, for a relation that stores
     tuples, while tuples hold it (`N relationship(s) remain; delete them or
     --prune-stale`): SpiceDB refuses to drop a relation that relationships
     use. A field-, const- or attribute-backed relation stores none. One
     query per package counts the tuples of every such stale relation. An
     admin-edited managed row and an unmanaged row (a consumer's own
     addition) are kept and reported too. An ordinary sync deletes no tuple;
     --force-overwrite attempts to delete every stale child, but the owner
     refuses if its stored tuples remain; --prune-stale retires
     the managed ones with the tuples naming them. A stale relation that only
     another definition's kept permission names, as an arrow's target
     (`parent->x`), is pruned: the policy still validates and that arm grants
     nothing, which takes away what a backed relation granted through it.
  5. Detect orphans: PackageManagedRecord with no matching .zed fragment (a
     removed definition or caveat, and the children of a removed definition).
     Reported as warnings; deletion requires --prune-stale or
     --force-overwrite.
  6. Validate cross-package references.
  7. Publish a fresh `SchemaGeneration.revision`, in the same transaction as
     the schema writes, and reset the in-process backend.
  8. Validate the composed policy (baseline and overrides) once, under the
     policy lock; a refused policy rolls the sync back and the command reports
     `CommandError` (the ORM owner raises `SchemaError`).
```

A deployment that runs plain `rebac sync` receives every changed declaration
on rows nobody edited. Both apply and `--check` execute the same write inside a
savepoint under the policy lock. The policy owner compares restrictive reach
before and after that write; sync has no separate prediction or stranding rule.
The trial fires Django `Schema*` model signals for the writes that emit them,
even under `--check`. Database effects roll back; signal handlers should defer
external effects with `transaction.on_commit()`.

Each newly unapplicable override is reported on stderr as
`rebac.W010: Override N (kind) would lose its target or a local expression reference.`
One stdout summary, `Already-stale overrides before sync: N.`, counts existing
unapplicable rows. Losing policy reach of a `tighten`, `disable` or `recaveat`,
including an expired one, requires `--allow-stale-overrides`; neither
`--yes` nor `--force-overwrite` confirms that loss. The refusal names each override
and lost `type#name`, including names behind named permissions. Arrow-target loss
alone is not W010: the override remains applicable, with the missing arm empty.
The flag acknowledges that loss; it does not delete the override. Later syncs
that lose no further policy reach, including `--prune-stale --yes`, succeed
without repeating the flag. An already-stale override can still lose another
previously present name, which requires fresh confirmation.

`--check` and refusals roll back schema, relationship, ownership, audit and
generation changes, including creation of a missing generation row. Inside a
caller's `atomic()` or manually managed transaction, only the command's own
savepoint is rolled back: earlier writes remain and the transaction stays usable.
An accepted apply commits only its own transaction. Check uses the apply row
messages (`~ updated`, `- pruned`, and retirement counts) for changes it rolls
back. It exits non-zero when apply would refuse, with the same reason, or when
drift exists; otherwise it prints `OK — no drift.` and succeeds. Apply prints
`Sync complete.` only after acceptance.

This transactional check requires a **writable primary connection**, with the
same write privileges as apply. PostgreSQL read-only transactions
report `cannot execute SELECT FOR UPDATE in a read-only transaction`; hot
standbys cannot serve this check either. A role lacking the required table privileges reports `permission denied`.
The policy owner creates the generation row if absent, so concurrent writers
still serialize. Check rolls that creation back as well.

An ordinary sync never prunes a definition or a caveat the source no longer
declares, edited or not. Deleting a definition cascades to every relation and
permission under it, admin-edited and unmanaged ones included, and leaves the
tuples of its type naming nothing; a caveat still conditions the tuples that
carry its name and any kept relation that allows it. Neither can be decided
row by row as a child is, so both wait for `--prune-stale`, which retires them
with those tuples, or `--force-overwrite`.

Package moves under either `--force-overwrite` or `--prune-stale` transfer
ownership while preserving the definition, permission and caveat row identities,
so overrides retain their targets.

The whole sync is one policy write: it locks the `SchemaGeneration` row
before it reads or writes a schema row and holds the lock until it commits.
Without the explicit retirement mode it writes stored schema rows only.

#### Explicit retirement of package-owned policy

`sync --prune-stale` extends the same sync transaction to retire package-managed
schema fragments absent from current source. It validates every installed schema
before writes, including when `--package` limits the selected package. It covers
removed packages, installed packages without their former permissions file, and
removed definitions, relations, permissions and caveats. `--package` restricts
retirement to that package even when the package is no longer installed.

The mode is independent of `--force-overwrite`: the prune pass retires managed
records whether or not `--force-overwrite` is given, and never selects live
`no_update` rows or unmanaged policy on its own; `--force-overwrite` alone
still deletes stale children including unmanaged ones, and with both flags the
tuples of an unmanaged stale relation are retired too. A stale child row is
reported as "retired by --prune-stale" when a managed record owns it, and as "unmanaged; --force-overwrite to
delete" otherwise. Explicitly retiring a managed parent definition uses
Django's native cascade for its children, including unmanaged children; their
foreign keys cannot survive without the parent. This matches existing forced
retirement. Retired managed rows are removed regardless
of `no_update`; the explicit flag authorizes retirement, not replacement of live
edits. A definition moved to another source package keeps its live target and
relationships. Its managed metadata transfers to the current source owner when
that owner has not synced yet; an obsolete duplicate claim is removed. This also
preserves `no_update` for a later ordinary sync after a scoped retirement. The
same applies to transferred relations, permissions and caveats.

When a definition, relation or caveat is retired, the tuples naming that
type (at either end), that relation (as the relation or the subject relation)
or that caveat are deleted through the active relationship model's queryset,
and in registry storage the `RebacResource` rows of a retired type go with
them, as `cleanup_identities` removes them for deleted objects. The command
reports the number of tuples per retired fragment, in `--check` as what it
would delete. Tuples live on `router.db_for_write` of the relationship model;
retirement refuses, with a `CommandError`, to run against a policy alias that
is not that alias, and skips a database the router does not migrate the model
to. Retirement, ordinary sync writes, tuple cleanup and the policy revision
share the existing policy lock and transaction; final stored-policy validation
can roll them all back. Deleting the tuples is a deliberate `LocalBackend`
divergence, listed under § SpiceDB conformance suite: SpiceDB's `WriteSchema`
refuses to drop a relation while relationships use it.

`--prune-stale` requires confirmation or `--yes`. `--check` requires neither,
reports retirement as drift and rolls all writes back. Ordinary sync behavior is
unchanged; `--force-overwrite` retains its separate overwrite and stale-child
behavior. Use both flags only when replacing edited live policy is also intended.

**There is no implicit "first install" path that bypasses `no_update`.** A clean DB has no `PackageManagedRecord` rows, so case 3c applies naturally and no overwrite is needed. This avoids Odoo's [bug #1023615](https://bugs.launchpad.net/openobject-server/+bug/1023615) class of upgrade footguns.

---

## Determinism

Build output (`effective.zed`) is **byte-identical** across runs, machines, Python versions, and Django versions. Conventions enforced by the build:

1. **Definition order**: alphabetical by name. NOT insertion order (depends on app loading sequence, which varies).
2. **Relations / permissions / caveats within a definition**: alphabetical by name.
3. **No timestamps in generated files.** A content hash is computed from the *sorted, canonical inputs* and emitted as a comment header.
4. **All set / dict iteration: `sorted(...)`.** Filesystem walks: `sorted(os.listdir(...))`.
5. **Generator-version stamp**: `// Generated by django-zed-rebac 1.0.0` — pinned to the installed version.
6. **Feature directives**: emit `use typechecking` exactly once and emit
   `use expiration` when any source uses the directive or declares a relation
   with expiration.

CI determinism test: run `rebac build-zed` twice in a tmpdir, byte-diff. Failure on any difference. Mirrors `manage.py makemigrations --check`.

---

## Migration safety

| Risk | Mitigation |
|---|---|
| Initial install creates a `Relationship` table with billions of rows expected | Indexes shipped in `0001_initial.py`. Migration is idempotent. |
| Project running `--backwards` to before `rebac` was installed | Every `RunSQL` operation has `reverse_sql`. The full schema is reversible. |
| Swappable `Relationship` model adopted post-install | The shipped relationship tables are concrete models; automatic swappable-model migration wiring is not implemented. |
| Adding `expires_at` later (back-port to existing relationships) | `expires_at` is nullable; existing rows get `NULL`. No data migration needed. |
| Multi-tenant prefix added later (`REBAC_TYPE_PREFIX`) | Automatic relationship retyping is not implemented. Plan a data migration before changing stored type identities. |
| Package upgrade silently overwrites admin schema edits | `no_update=True` on `PackageManagedRecord`. Sync applies a changed declaration only to a row that still holds what the last sync wrote; an edited row is kept and reported as drift. Force-overwrite is explicit. |
| Upgrade of a populated relationship table (`0008`) | `0008` adds `caveat_key` to `Relationship` and `RelationshipRegistry` with an empty default, then fills it for existing rows in primary-key order, 1,000 rows per batch, through the ORM. Its reverse drops the column. |
| Upgrade from a release that kept derived tables (`0007` → `0009`) | `0007` creates the tables `IndexTerm`, `IndexEdge`, `IndexMember`, `IndexCover`, `IndexWork` and `IndexState` and the columns `SchemaGeneration.index_revision` and `index_program`; `0009` drops them, referencing tables first, and creates the `SchemaGeneration` row with an empty revision when it is absent. Nothing reads those tables, so no data is carried over and no command runs after `migrate`. A fresh install runs both migrations and ends with the same tables. |
| Database without a published policy | The generation row exists with an empty revision. Every permission statement is fenced out and reads are closed until `rebac sync` publishes a revision. |
| Legacy database objects on upgrade or reversal | Fresh installs create no REBAC triggers/functions. `0005` creates the revision table without seeding row 1; its `RunPython(noop, uninstall, atomic=False)` cleans up legacy objects on reversal. `0006` retains forward cleanup and schema-owner model options. |

---

## Lessons from Odoo 19 — footguns we avoid

Odoo 19's `ir.rule` / `ir.model.access` / `env.su` / `with_user` system covers most of the same surface this plugin does and has a 15-year track record of production deployments. Four specific patterns there have repeatedly caused privilege-escalation, data-leak, and migration bugs. We engineer them out by design. Each item below names the Odoo failure mode, then the explicit non-feature in `django-zed-rebac`.

### 1. Sudo does NOT propagate through relationship traversal

**Odoo behaviour:** `record.sudo().lines.user_id` reads `record`, AND its `lines`, AND each line's `user_id` in sudo, because the `env` propagates across every recordset traversal. Once a developer writes `.sudo()` anywhere, every related read in the same chain bypasses checks. This is the canonical source of "I only sudoed for one thing" privilege-escalation bugs in mature Odoo deployments.

**Our behaviour:** `instance.sudo(reason=...)` flips the bypass flag for *this instance only*. Native to-one field redaction keeps a traversal-only reader and ignores that sudo flag; other actorless instances use ambient relation scope, while roots loaded by sudo/system querysets retain their native-read bypass marker. The traversal reader does not pin writes, checks or related managers. Scoped related managers and guarded loaders resolve their own actor, preferring a pin to ambient context. An ambient `with sudo(reason="..."):` block covers those scoped related reads without a pin. Otherwise, call `.sudo(reason="...")` explicitly on the inner queryset; with `REBAC_AUDIT_ENABLED = REBAC_AUDIT_BYPASSES = True`, the audit log records each bypass independently.

**Why:** transitive sudo is a contagion. Cutting it at every relationship boundary forces each bypass to be greppable, auditable, and intentional. The cost is verbosity; the win is "no surprise sudo".

### 2. No implicit "owner from `create_uid`"

**Odoo behaviour:** `ir.rule` filters routinely use `('create_uid', '=', user.id)` to mean "I created it, so I can edit it." Owner identity is derived from an audit column written automatically. Consequence: ownership is non-transferable (you can't grant someone else ownership without overriding `create_uid`, which breaks audit), and ownership is non-revocable (the column is required and the row tracks who first wrote it forever).

**Our behaviour:** ownership is an explicit `Relationship` row — `<resource>#owner @ auth/user:<id>` — written by your `post_save` signal handler or application code at create time. The audit columns (`created_by`, `created_at`) on your model are independent.

**Why:** explicit ownership is transferable (delete the row, write another), revocable (delete the row), and pluralisable (multiple owners on one resource). None of these are possible when ownership is conflated with audit. An admin granting you ownership of something you didn't create is a routine operation here; in Odoo it requires hand-overriding `create_uid`, which security-conscious deployments forbid.

### 3. No magic context keys for permission scope

**Odoo behaviour:** `allowed_company_ids`, `force_company`, `bin_size`, `mail_create_nolog`, `tracking_disable`, and a long tail of others. Each is an ambient context key that some part of the rule pipeline consults. Many are undocumented; some are checked in two places that disagree on default; a few have caused multi-tenant cross-bleed bugs over the years.

**Our behaviour:** the only ambient lever is `current_actor()`, populated by `ActorMiddleware` for HTTP and explicit `actor_context()` blocks for tasks. It is read-only at the call site (mutate via `set_current_actor()` only at framework boundaries — middleware, Celery handlers). Per-queryset `.with_actor(actor)` always wins; there is no path by which an ambient context override can mutate an explicit local scope.

**Why:** "where does the scope come from?" is a question with one answer. For tenant scoping in a single-DB SaaS, use `REBAC_TYPE_PREFIX` (process configuration: one process, one prefix) or model the tenant as a resource type with its own `member` relations. Don't add a magic context key.

### 4. Soft-deleted rows participate in permission checks

**Odoo behaviour:** rule evaluations toggle `active_test=False` per call because rules must consider archived rows too. The discipline is informal — every ORM caller has to remember to flip it for permission contexts and back for normal reads. Easy to miss; bugs surface as "I have `delete` on this row but the admin UI says it doesn't exist".

**Our behaviour:** archived/inactive rows are visible to permission evaluation by default. Soft-delete is orthogonal to permission scope. If you want to hide archived rows from a list endpoint, filter at the queryset level (`Post.objects.with_actor(u).filter(archived=False)`) — but permission evaluation does not exclude them: the compiler reads model rows through `_base_manager`.

**Why:** an admin with `delete` on a soft-deleted resource needs to be able to un-archive it. If the permission layer hides it from them, the admin's only recourse is to bypass the layer entirely (sudo / direct SQL) — which is exactly the failure mode we're trying to prevent. Make the policy explicit: archived ≠ inaccessible.

### Cross-reference

These four are highest-impact. The full Odoo 19 research note (with file/line citations into the upstream tree) lives at `../odoo-research/notes/01-permissions-security.md` for contributors auditing edge cases. If you're proposing a new feature that resembles `ir.rule.domain_force` (Python evaluated at runtime against ambient context), `_check_company` (cross-relation invariants enforced at write time), or a new ambient context key, read the research note first; chances are we've ruled it out by design.

---

## Testing

### Measuring scope sizes

Run `rebac scope-sizes --reader auth/user:42 --lift-limits --output sizes.jsonl`
in a **dedicated process on a stationary database copy**. Repeat `--reader`
and optionally `--model app.Model`. With DEBUG off, also pass
`--i-know-this-resets-kept-statements`. This runs full reads and, on
PostgreSQL, EXPLAIN ANALYZE. It changes settings temporarily and clears kept
statements. Never run it alongside requests. No setting lifts the limits.

`rebac.testing.scope_sizes(models=None, readers=(), *, actions=None, lift_limits=False)`
yields one dictionary per model, permission, reader ordinal (zero based in
input order), origin and combination of mechanisms. It selects concrete
resource models and non-field permissions by default. Pass a mapping from
model to permission names to override that selection. It uses the model's
read route and the active relationship route. Roots and embedded filters
read resource identities. Candidate projections use the first 1, 16 and 256
non-null identities in order, repeating the last to fill a batch on short
tables. An empty table uses a synthetic identity. `sampled` counts actual
distinct identities. The candidate route is the relationship read alias.
`pruned` uses a fresh evaluator with the configured actor profile switch.
The unpruned case leaves the evaluator closed and uses all declared types.
No identities, parameters, statement text or raw plans are returned.

Each row pairs `control` (compiled) with `candidate` for keys and keys-reach,
with and without pruning and with the row flag on and off. `current` reports
the actual decision under the installed limits. Without lifting it is also the
candidate. With `lift_limits=True`
the candidate runs again with the size checks lifted. Compare `equal` and
the error classes before interpreting sizes. Times are milliseconds.
Preparation covers building the query through dispatch. Execution covers
the database call and fetching the answers. PostgreSQL planning and execution
times, planning memory where available and node types come from a separate
execution of the same queryset through Django's explain API.

The scope record counts expanded selects, distinct lookups, levels, binds,
expression height (`height`), maximum compound SELECT width (`compound_terms`),
delegated definitions and references on the description, including on a
size refusal. `refused_by` names the first quantity over its limit.
A compiled statement without a lowered description has no structural counts.
Physical costs describe the **actual template**, even on fallback. `named`
counts each definition once, `in_place` expands every reference and
`placed` measures this vendor's placement. Each gives bytes, binds, selects,
cursor estimate and nesting. Whole-statement totals include the surrounding
application query. A constant false fragment has no template or lookups.
Its physical counts include the fragment itself. Empty roots dispatch
nothing.

### Specification

The executable specification in `spec/` is the library's correctness gate.
It observes only documented public APIs. Its generator writes Zed and facts
without importing library parsers, renderers or evaluators; the same world goes
to `LocalBackend` and a pinned SpiceDB. Field and constant backings are projected
from the generated rows into oracle tuples. Django integration contracts are
asserted through their documented consumer surfaces. The retired walker,
compiler-unit and in-process reference suites are not correctness oracles.

Every test names existing IDs from `spec/contracts.toml` with
`@pytest.mark.contract(...)`. Missing or unknown IDs fail collection, including
before shard, `-k` and failed-only selection. At the end, the controller reports
how many entries of each priority are named by collected tests and lists unnamed
P1 entries. This is coverage of named contracts, not a count of passing tests;
a partial module selection reports its own collection. **For 0.42.0, missing P1
coverage reports but does not fail.** The remaining coverage follows in 0.42.x;
existing test failures always fail. See [proposal 0029](proposals/0029-specification-suite.md),
which supersedes proposal 0010.

The supported runtime remains Python 3.14 × Django 6.1 (`pyproject.toml`).
`spec/settings.py` reads dimensions once per process:

| Dimension | Values |
|---|---|
| Vendor | SQLite, PostgreSQL 16, MySQL 8.4 |
| PostgreSQL binding | client; server with `prepare_threshold=0` |
| Relationship layout | denormalized, registry |
| Read mechanisms | library defaults, all on, all off, each of the seven switches alone, or `keys` with the other defaults |
| Evaluator scope | none, request |
| Second database | none, same vendor, other vendor |

Tests parametrize a dimension only when it is the subject of that test.
Each worker and matrix shard owns its test databases, including local runs
against one shared PostgreSQL server. Scenarios commit before observation and flush
afterwards; every oracle example and shrink has an isolated bearer token.
PostgreSQL JIT is disabled in the specification connection options. Real
server-side binding tests parameter inference; no test-side SQL pattern scanner
stands in for that run. Only the spec app's migrations disable automatic
preparation for their multi-command Django DDL. Contrib and rebac migrations
retain `prepare_threshold=0`; it is restored after each spec migration and
remains enabled for all test observations. The scale suite measures client-binding plans only.

Hypothesis profiles and their per-test timeouts have one definition in
`spec/conftest.py`: `dev` uses 8 examples / 900 seconds, `pr` 64 / 1,800 seconds,
and `nightly` 512 / 14,400 seconds. PR generation is derandomized; dev and nightly
retain examples under `spec/.hypothesis`. Generation, targeting and shrinking
remain enabled. Pytest order is randomized with a printed seed (`SPEC_SEED`,
137 locally and the workflow run ID in CI); it does not reseed each test.
An unavailable oracle is an error, never a skipped pass.
The 16-level caveat diamond compares with SpiceDB in every profile. The 22-level
oracle comparison runs only in `nightly`: that RPC took about 33 seconds alone
and exceeded its 120-second deadline under load. Library-side refusal and memory
assertions remain in every profile, including `pr`; elapsed-time bounds apply only in `nightly`, as shared runners can delay
otherwise correct checks.

### Paired read sweep

`rebac.testing.compare_mechanisms` measures the cost of a caller's read.
`rebac.testing.sweep` checks equality. Both change process settings and clear
kept statements. Use them only in tests and benchmarks, never in a running
application. Keep the data, routing and policy fixed throughout a sweep.

```python
from rebac.testing import sweep

report = sweep(
    [Post, Comment], readers, control={}, candidate={"REBAC_ROW_SCOPE": True},
    actions={Post: ["read", "write"]}, seed=17,
)
assert report["equal"]
```

A cell is one model, action and reader. Readers resolve to subject references.
With `models=None`, the sweep selects every installed model that stores rows
and declares a resource type. Omit `actions` or leave a model out of the
mapping to select every declared permission except a field gate. Read gates
recognise concrete fields and their aliases. Write gates match field names
as they do on writes. A permission with a similar prefix on a nonexistent
field remains a question. Every selected model appears in `models` with its
label, resource type, actions and database. A model with no cells fails the run,
including a missing definition or an explicitly empty action list.

Both settings mappings override the same project settings. Before reading
any cells, the sweep raises `ValueError` for unknown names, invalid values or
`REBAC_ENABLED=False` on either side. Unenforced reads compile no permission
statements, so they cannot exercise reuse.

The sweep also refuses identical effective settings. The error shows each
overridden name and both sides' requested and resolved values. `default`
means that side inherited the project's value or the library default.
For example, actor profiles are on by default, so requesting them on the
candidate alone can produce
`REBAC_ACTOR_PROFILES: control default -> True, candidate True -> True`.

The report records the values read through `app_settings` on both sides for
the union of the overridden names. Each model's resource rows, including
the unscoped sample pool, are read on its own routed read alias. Relationship
identities and the public point APIs use the relationship read alias.

Each cell runs under both settings, including when a mechanism falls back.
Each side starts cold after a reset. Warm opens a fresh `evaluator_scope()`
with the statements left by cold. A final seeded pass shares one evaluator
across settings changes without a reset. It alternates sides and rotates
models and readers. A single model or reader cannot alternate, and with just
two choices strict alternation would tie each to one side. Coverage takes
precedence at those boundaries. The default seed is zero.

Each visit compares the multiset of scoped wire ids, a distinct projection
and a fresh `count()`. Duplicate ids or disagreement within a visit fail it.
The cold control supplies the point samples. Take up to eight ids each from
the result, other table rows and identities named without a row, exhausting
small sets. Add a synthetic id outside those sets. Empty strata are
`absent`. Compare `check_access`, `held`, `held_many` and `check_bulk_permissions`
separately with the same API on the control. Both check APIs compare the
complete three-state answer, including missing parameters and reason.
A tuple can grant access to an identity absent from the table.

The JSON report records the seed, interleaved order, relationship database,
paired settings and any run issues. A change in the active policy revision
or the process's relationship generation between start and end fails the run.
These checks cannot detect every concurrent change to the fixture.

Each cell names its reader, model and action and reports sample strata,
counts, id differences and exceptions. The sweep hashes sampled and differing
ids and exception messages before returning. Each reading counts SQL
statements and UTF-8 bytes across the participating aliases, excluding fixture
discovery. It also counts statement builds (`compiles`), kept hits (`hits`)
and the hits on statements used in an earlier reading (`prior_hits`).
Totals are available per cell and for the whole sweep. For the interleaved
pass only reuse across steps of that pass qualifies. Hits within a single
step cannot establish coverage. Without cross-step hits, `interleaved` says
`not exercised` and the sweep fails. Switching read mechanisms preserves a
stored policy across steps. Changing a backing identity setting invalidates
that policy even with no explicit reset.

An empty manifest, a missing or duplicate visit, any exception (including
matching exceptions) or any change from the cold control also fails the sweep.

### The policy benchmark and retained checks

Only checks without a replacement remain under `tests/`:

- `test_capture_plans.py`, `test_scope_plans.py`, `test_scope_scale_limits.py`,
  `scope_scale_limits.py` and the frozen limitation manifest retain cost and plan
  measurements, including complete identity-probe decision and shape guards.
- `bench/`, `benchapp/`, `benchmark_scope.py` and `settings_bench.py` retain
  exported policies and generated data. `make bench-smoke` checks the tiny
  scenarios and sweeps all stored resource models and their non-field
  permissions against each mechanism. `make bench-scope` measures the small
  scope benchmark. [The benchmark guide](../tests/bench/README.md) describes
  larger `build`, `read` and `census` runs.
- `test_schema_generation_vendors.py` keeps PostgreSQL 16 / MySQL 8.4 schema,
  upgrade and identity contracts; `schema_vendor_support.py` contains only
  their extracted helpers. Historical trigger fixtures are upgrade data only.
- `typing/` and `test_manager_typing.py` keep positive and negative typing
  contracts. Strict mypy and Pyright continue to use `tests/typing/`.

Their settings, test app, migrations and isolation fixtures remain because
these checks need them. There is no dependency from `spec/` on this old project.
The old behavioural suite, reference sweep and walker oracle are deleted.
These retained checks run nightly; typing also runs in quality. Scale runs
alone, without other workers competing for its planning and memory budgets.

### Test tiers

| Gate | Command / profile | Contents and budget |
|---|---|---|
| Local change verification | `make check`, `dev` | Ruff and formatting, strict mypy, Pyright, manager typing, then the entire SQLite specification with a request scope and same-vendor second database. No slow-test exclusion. |
| Local PostgreSQL verification | `make test-pg`, `dev` | The entire specification on PostgreSQL, not a marked delta. Requires `REBAC_TEST_POSTGRES_URL`; binding and other dimensions may be set in the environment. |
| Local MySQL verification | `make spec-mysql`, `dev` | The entire specification on MySQL 8.4. Requires `REBAC_TEST_MYSQL_URL`; layout, scope and second database may be set in the environment. |
| Pull request | `make spec-ci`, `pr`, plus quality | Six configurations below, each with four pytest-split shards and three workers per shard; predicted wall time must stay below 480 seconds including setup. Quality runs pinned actionlint 1.7.12, `uv lock --check` and `make quality`. Test commands retain a 660-second budget and up to 10 seconds to shut down; the whole job has a 12-minute limit. The single required aggregate retains the name `tier 1`. |
| Nightly / release | `make test-release`, `nightly` | The same six configurations, the two remaining `keys` combinations, four `keys-reach` configurations, MySQL 8.4 on both relationship layouts, mechanisms off and each mechanism alone on PostgreSQL server binding, and all retained checks. Specification shards have a six-hour ceiling, accommodating the nightly per-test timeout. Retained checks have 90 minutes. Scale runs separately. Never part of an ordinary fix loop. |

Pull-request configurations, also reused by the nightly (which retains twelve
registry shards for its larger example and volume counts):

| Configuration | Shards | Layout | Mechanisms | Scope | Second database |
|---|---|---|---|---|---|
| Python 3.14.9 SQLite | 4 | denormalized | default | request | same |
| PostgreSQL 16, server binding | 4 | denormalized | on | request | other (SQLite) |
| PostgreSQL 16, client binding | 4 | registry | default | none | same (PostgreSQL) |
| Python 3.14.10 SQLite 3.54 | 4 | denormalized | default | request | same; semantic modules only |
| Python 3.14.9 SQLite | 4 | denormalized | keys | request | same |
| PostgreSQL 16, client binding | 4 | registry | keys | none | same (PostgreSQL) |

**The `keys` configuration** ([proposal 0030](./proposals/0030-row-scope-through-keys.md#how-it-is-accepted)).
`REBAC_SPEC_MECHANISMS=keys` sets the string `REBAC_ROW_SCOPE = "keys"`
and leaves the other switches at their defaults. Run the full specification,
including the `SEM.*` SpiceDB contracts, with this value on both layouts.
Pull requests cover SQLite denormalized and PostgreSQL registry. Nightly
also covers SQLite registry and PostgreSQL denormalized. All four combinations
run nightly with `REBAC_SPEC_MECHANISMS=keys-reach`, which additionally enables
`REBAC_CONSTANT_ARM_REACH`, `REBAC_EVEN_EXCLUSION_FACTS` and
`REBAC_CHECK_ROW_SCOPE`. Keep a compiled control with `REBAC_ROW_SCOPE = False`
for comparison.

The SQLite `keys` benchmark census renders each control and candidate with
both the SQLite and PostgreSQL compilers. It compares bind counts and UTF-8
bytes without executing the measured statements. For every compiled fallback
compare the full template key, SQL bytes and ordered parameters with the
compiled control. Nightly covers every permission in each layout's job.
For both modes, replay the same reader sequence with definition sharing
disabled in the test and enabled. Compare SQL bytes, ordered typed operands
and template keys for every render, including lowered and embedded scopes.
Compare the small sample and a per-row projection through a generic pointer
and a lineage across three process hash seeds. The default and keys PR jobs
check the same frozen dispatch digests under different seeds in each layout.
Dev and PR take every 64th permission starting at zero-based index 39
separately for eligible permissions and those refused under both row-flag
settings, and run both layouts in the same job. All
profiles also exercise two forward keys to one stored relation, repeated
uses under different permissions and a generic pointer to the same targets.
These cases use a separate policy on the benchmark models so the original
sample stays fixed. Each selected permission retains every reader, mechanism,
row-flag state, pruning state, origin and candidate width.
Once per layout, compare whole statements for the benchmark's repeated
embedded read and for two related reads of the same permission alongside
a lowered scope. Include the surrounding query and count each definition
where the vendor writes it. Neither UTF-8 bytes nor binds may increase.

Nightly additionally runs MySQL 8.4 on four shards per layout: denormalized with
a same-vendor second database, and registry with SQLite second. Both use the
default mechanisms and a request scope. The PR configurations stay unchanged.
MySQL exercises atomic rollback and retry for InnoDB deadlock victims; the
binary lock-order assertion is PostgreSQL-only. Stored membership closure is
checked unchanged at 3,000 tuples with its statement-local recursion hint.

The SQLite 3.54 semantic modules are explicitly listed in
`.github/workflows/run-spec.py`: `test_semantics.py`, `test_semantics_fixes.py`,
`test_semantics_review.py`, `test_builtins.py`, `test_divergences.py`,
`test_liveness.py`, `test_language_liveness.py`, `test_read_surfaces.py`,
`test_preflight_semantics.py`, `test_partial_caveat_macros.py`,
`test_partial_caveat_surfaces.py`, `test_caveat_short_circuit.py`,
`test_caveat_values.py`, `test_residual_budget.py`, `test_schema_refusals.py`
and `test_schema_review.py`. The full configurations run every family.
The runner refuses a mismatched SQLite version.

The matrix runner is shared by CI and local release verification. For example,
`make spec-ci SPEC_CONFIG=postgres-server SPEC_SHARD=2 SPEC_PROFILE=pr`
reproduces a PR shard. `pytest-split --splitting-algorithm=least_duration` reads
`.github/workflows/spec-durations.json`; it partitions by node ID independently
of random ordering. The weights take the maximum for each node across the
merged branches. They include completed PR timings from GitHub runs
49178875624, 49178877469 and 49274381286 and earlier retained weights.
The committed input must stay unchanged for a whole matrix.
Use `--spec-durations-output=PATH` to record timings separately; CI uploads them
and prints each shard's actual wall time and seed in the job summary. Refresh
split weights deliberately between runs, normally after a complete green PR run.
Download all `spec-pr-*` artifacts and validate the complete artifact set using
the source run's recorded shard counts. An exit-124 shard can contribute only
tests confirmed `PASSED` in its job log: discard setup-only/incomplete timings.
Merge completed per-test timings by taking the maximum for each node across
configurations, and ensure every collected node has a weight. Write sorted JSON
with a trailing newline, review the diff, and verify the next PR run's wall times.
The initial seed needed one-time scaling because it predates the caps; subsequent
measurements already reflect those caps and must not be scaled again.
[CONTRIBUTING.md](../CONTRIBUTING.md#ci-and-timing-weights) gives the commands and
checks for a complete artifact set. Do not use nightly or failed-test timings.

The first GitHub run measured 467 distinct tests; ten completed cases took
150–486 seconds each. Five shards exceeded 660 seconds with tests still pending,
so their terminal summaries do not establish complete passes. Eight generated
cases now use `spec/conftest.py::pr_budget`, targeting 90 seconds from the rounded-up
slowest measurement at 64 examples. Under `pr`, the two `test_all_read_surfaces`
aliases use 11 examples each; `test_plain_actors` uses 33 for algebra, 37 for tuple
arrows, 29 for field arrows and 19 for mixed; mixed subject-set actors use 38;
caveat permission-language cases use 29. Other properties retain 64. Independent
construct and language liveness samples retain 64-example budgets and their
30% thresholds; finite strategies may exhaust earlier.

PR volume cases use 10,000 plain readers/nested members and irrelevant caveated
targets instead of 30,000, and 10,000 decided caveat instances instead of 33,000.
For the latter, SQLite's actual bind limit is lowered below the row count during
the checks and restored afterwards, so a placeholder per instance still fails.
All assertions and comparisons remain. Dev keeps 8 generated examples and full
volumes; nightly keeps 512 examples and full volumes, including the existing
22-level oracle comparison.

With the refreshed weights and four shards per configuration, the maximum
predicted wall time is 265.00 seconds for a full-suite shard and 244.36 seconds
for a SQLite 3.54 semantic shard: sum of weights / three workers + 60 seconds
for setup, below the 480-second planning target. This leaves room for indivisible
tests and worker imbalance within the unchanged 660-second command budget.
The prediction uses completed measurements; interrupted cases still need fresh
timings. **Qualify the passing budget with the next green GitHub run**, including
setup. Allow minutes for local `make check`; it runs the complete dev suite.

`.github/workflows/ci.yml` runs on pull requests and manual dispatch. Its
`tier 1` aggregate runs even after a dependency fails or is skipped, and requires
quality and every configuration/shard to succeed. Branch protection retains
its current check name. `.github/workflows/release.yml` runs nightly on the
default branch and on dispatch. A failure opens or updates one "Nightly failure"
issue with the run and failing jobs; a successful run closes it. The issue job
runs only when the workflow is not cancelled, leaving the issue unchanged on
cancellation. Nightly example databases are cached and failure artifacts
include shrunk counterexamples.

Publishing, including a manual publish, requires both the merged PR's successful
`tier 1` aggregate and the latest scheduled or dispatched Release run on the
exact tagged commit to have completed successfully. An older successful nightly
cannot hide a newer failed or pending run. For the first release after the merge,
dispatch `gh workflow run release.yml --ref main` immediately and confirm that
the run's `headSha` is the merge commit intended for the tag. Dispatch accepts a
branch or tag, not a SHA. Wait for the whole run, including scale and both schema
vendors, to pass before tagging that commit; the publish job reads that result.
If the tag already exists, dispatch `release.yml --ref <tag>`, wait for success
and rerun the failed publish workflow. A run on a later `main` commit cannot
qualify an earlier tag, and manual publishing uses the same gates.

For local work, `make spec ARGS='path/to/test.py::test_name'` or
`make test-fast` (`--lf --ff -x`) is the fix loop, with at most four workers.
Run `make check` once after it is green, plus `make test-pg` when SQL,
transactions, locking or migrations changed. Run the nightly matrix only on
request. `make pg-up` prints a PostgreSQL URL; `make pg-down` removes that
container. `make spicedb-up` starts the pinned `serve-testing` image and prints
`export REBAC_TEST_SPICEDB_ENDPOINT=127.0.0.1:50051`. Local release runs need both
servers, vendor drivers/Docker, and an installed Python 3.14.10 for SQLite 3.54
(or `SPEC_SQLITE354_PYTHON`). They never install dependencies automatically.

<a id="spicedb-conformance-suite-planned"></a>

### SpiceDB conformance suite

SpiceDB v1.57.1 is pinned by digest in `spec/surfaces/spicedb.py`; the fixture,
`make spicedb-up` and CI read that same value. Every PR quality/suite job starts
it with `serve-testing` in a step (service containers cannot pass the command)
and exports the endpoint. The fixture only connects; it never replaces an
unavailable server with a library oracle.

The generator and oracle import no library code. Ordinary scenarios supply
identical schemas and facts to each engine. Built-ins use a test-owned
translation: `authenticated` becomes a wildcard relation for every declared
non-anonymous type; `anonymous` becomes one concrete singleton whose oracle ID
maps back to `*`. That translation covers plain actors and the canonical
anonymous actor; qualified actors have their own direct comparison family.
Every oracle read requests full consistency. Checks compare all three states
and missing context; resource and subject lookups compare definite results.
Caveats, expiration, arrows, wildcard constraints, recursion and residual bounds
have explicit families. Tests also compare public read surfaces against each
other. A mismatch shrinks to a counterexample and remains a failure.

- **Deliberate divergences** are listed here and nowhere else, and each has a
  test pinning our side:
  - legacy identifiers accepted in 0.42.3 remain accepted with `rebac.W023` when
    SpiceDB's naming grammar refuses them; syntax already refused stays refused.
    The supported local subset also excludes slash-separated, non-ASCII and
    digit-leading caveat names and bare `use` definition/caveat names, which
    SpiceDB accepts;
  - relations colliding with built-in subject references (`anonymous` and
    `authenticated`) are refused on new admission, even though SpiceDB has no such
    built-ins and accepts those relation names. Existing stored collisions report
    E029 without changing runtime load behavior in 0.42.4;
  - the depth bound: a recursive permission other than stored subject-set
    membership is a lower bound at `REBAC_DEPTH_LIMIT`, and a
    point check that cannot be decided within it raises
    `PermissionDepthExceeded` (SpiceDB fails at its own dispatch limit). The same
    refusal applies when an uncertain residual exceeds 100,000 nonterminal
    Boolean nodes or 200,000 distinct uncached reductions, including intermediate
    diagrams in caveated stored subject-set components;
  - CEL package-prefix parameter names that cel-python cannot bind (currently
    `google`) are refused at schema load, although SpiceDB accepts them;
  - JSON numbers in `any`, `map<any>` and `list<any>` become CEL doubles.
    cel-python 0.5 cannot compare those doubles with CEL integers: expressions
    such as `attrs.n == 1`, `1 in attrs`, `attrs[0] == 1` and
    `attrs == [1, 2]` raise `CaveatUnsupportedError` where SpiceDB answers.
    This fails closed. Use double literals (`attrs.n == 1.0`, `1.0 in attrs`,
    `attrs[0] == 1.0`, `attrs == [1.0, 2.0]`) for dynamic numeric values;
  - caveat conversion refuses integers outside the signed 64-bit range (also
    the upper limit for `uint` context), fractional numeric strings that
    SpiceDB rounds to integers (`"1.000000000000000000001"`), and numeric strings
    yielding non-finite doubles. SpiceDB saturates out-of-range integers and
    accepts infinity; local checks raise `CaveatUnsupportedError` instead;
  - timestamps and durations with nonzero sub-microsecond precision, and
    timestamps outside Python's datetime range (year zero or an offset of
    24 hours), raise `CaveatUnsupportedError`. SpiceDB accepts these inputs;
  - a known CEL operand that errors beside an unknown operand can remain
    `CONDITIONAL_PERMISSION` locally where SpiceDB reports an evaluation error.
    For example, `(1 / n) > m` with only `n=0` needs `m` locally. This
    conservative result never grants; supplying `m` raises the runtime error;
  - data cycles: a closure over tuples, a backed path or nested sets that
    converges within the bound answers exactly, where SpiceDB fails at its
    dispatch limit; a row on a cycle of a self foreign key is too deep in an
    upper bound;
  - `rebac.E016`: `LocalBackend` refuses a recursive component in which a
    permission of the component is reached through the right-hand side of
    `-`, or in which one expression uses permissions of the component more
    than once. Intersection with, and exclusion of, something outside the
    component is accepted. Tests pin the refusal;
  - a wildcard grant excludes qualified actors (`T:s#r`), matching SpiceDB
    LookupResources and narrowing Check. An intersection grants from its left
    operand and constrains with its right, matching LookupResources' traversal.
    Inside the right intersection operand or an excluded expression (right of `-`), wildcards cover qualified actors of their type as
    SpiceDB Check does. This constraint mode propagates through the operand,
    including nested exclusions. For a qualified actor and a wildcard `public`,
    `viewer & public` can grant while `public & viewer` cannot, although SpiceDB
    Check grants both. LookupResources follows this decision.
    LookupSubjects additionally intersects the decision with a compiled bound
    where wildcards never supply qualified identities, even in intersections,
    matching SpiceDB LookupSubjects. Thus a qualified `viewer & public` can
    pass Check and LookupResources but be absent from LookupSubjects. A qualified
    `viewer - public` is absent locally even when SpiceDB LookupSubjects lists
    it: no local subject result exceeds either Check or LookupSubjects;
  - permission names as stored subject-set suffixes (`viewer: group#view`) are
    refused even though SpiceDB accepts them. Use a concrete relation and an arrow
    to the permission. Reflexive permission-qualified checks are supported;
  - expiration-trait removal refuses while any expiring tuple remains, including
    expired rows. SpiceDB accepts an expired-only remainder and reinterprets
    those rows as live. Requiring deletion first avoids different decisions
    after the migration (`spec/test_sync_stranding.py::test_expiration_removal_matches_spicedb`);
  - expiring schema overrides (compared as two effective schemas, before and
    after the deadline);
  - `check_new` (no SpiceDB equivalent);
  - `rebac sync --prune-stale` deletes the tuples naming a retired
    definition, relation or caveat in the same transaction as the schema
    write, where SpiceDB's `WriteSchema` refuses the write while such
    relationships exist (pinned by
    `spec/test_divergences.py::test_d6_prune_stale`).

  Any other difference is a `LocalBackend` bug.

The package ships `py.typed` (PEP 561). Schema sync and determinism promises
are catalogue contracts observed through the public API; naming a contract does
not establish that every scenario has been covered.

---

## Versioning

`django-zed-rebac` follows SemVer while the project is below 1.0. Minor releases
may add public API and tighten alpha contracts; patch releases are reserved for
compatible fixes.

LTS support for older Django lines was dropped before 0.7.0. The package
currently targets Django 6.1.x and Python 3.14+. Package dependencies constrain
Django and its development stubs to the audited 6.1 line; support for newer
Django feature releases requires verification of the ORM hooks this package uses
(the private queryset, manager, validation and admin hooks it touches are
listed in the 0.30.0 changelog entry), and of the query resolution an embedded
queryset decided again relies on (public nested-query observations are in
`spec/test_databases.py`):
a resolved `Query` resolved again into its statement gives the same statement
(its outer references are already columns of that statement, and `bump_prefix`
returns early when the prefixes differ); `WhereNode.resolve_expression` clones the
nodes but assigns the sides of the lookups they share; `Query.resolve_expression`
keeps those sides and discards the node it resolved; and `Lookup.process_lhs`
resolves a condition again where its statement compiles. Database floors follow Django 6.1:
PostgreSQL 15, MySQL 8.4, SQLite 3.37. On PostgreSQL, psycopg's server-side
binding (`server_side_binding`) is supported beside the default binding, with
prepared statements at any `prepare_threshold`: statements are valid and return
the same rows and decisions, and plans are tested under the default binding
only. At threshold 0 PostgreSQL refuses Django's own two-command schema
statements, so use 1 or more where migrations run ([Testing](#testing)).

Public API (`rebac.*` direct imports + the schema language) is intended to be
stable across patch releases. `rebac._internal.*` is private.

---

## Roadmap

| Phase | Deliverable |
|---|---|
| **0.1.0 — MVP** | `LocalBackend`; schema parser + sync command; `RebacMixin` + manager + signals; `RebacPermission` + `RebacFilterBackend`; system checks; sync/check commands; first test matrix. |
| **0.2.0 — Alpha hardening** | Schema-level built-in actor grants; action-scoped read querysets; split request-path `sudo()` from framework-job `system_context()`; hot-path schema cache invalidation. |
| **0.3.0-0.9.0 — shipped alpha core** | `ActorMiddleware`; registry storage mode; evaluator/Zookie scopes; Strawberry adapter; field-level read gates; REBAC-safe relation loading; Strawberry-Django optimizer; field-backed structural relations; LocalBackend hardening. |
| **0.11.0 — MCP adapter** | `rebac.mcp.rebac_mcp_tool` decorator for FastMCP; actor resolution from request metadata (`REBAC_MCP_ACTOR_RESOLVER`); capability/resource gating; create-shaped actions via `create_relations`; sync, async, and streaming (async-generator) tool bodies. See [proposal 0004](./proposals/0004-mcp-tool-integration.md). |
| **0.11.x — async ORM scoping** | Verified the async ORM surface inherits scoping via Django's `sync_to_async` wrappers; closed the two bypasses (`aiterator()`, `aggregate()`/`aaggregate()`) that summarised/streamed rows outside the actor's scope. See Open questions § 3. |
| **0.19.0–0.22.x — retained features** | Filtered constants and generic paths; shared per-revision schema snapshots; policy-model write owners; scoped queryset embedding; metadata-derived versions and test isolation. |
| **0.23.0–0.24.2 — retained features** | Complete subject expansion in `lookup_subjects()`; the reference and differential suites; PostgreSQL CI and the tiered test suite; backed-edge write gates (invariant 5d); declared base managers; `rebac.schema_changes()`. |
| **0.25.0 — compiled permissions** | [Compiled permissions](#compiled-permissions--the-localbackend-read-path) are the single persisted `LocalBackend` read path ([proposal 0015](./proposals/0015-permissions-compiled-to-queries.md)): a permission is a query over the application's tables and the tuple table, the library stores no row per application row, recursion is unrolled to `REBAC_DEPTH_LIMIT`, gated queryset writes follow the key rule, and policy writes serialize on the generation row. Implemented; the trial on a consumer database at scale is pending. |
| **Next — SpiceDB conformance suite** | [SpiceDB conformance suite](#spicedb-conformance-suite-planned): generated cases checked against a pinned `spicedb serve-testing` in dev (`-m spicedb`) and CI; test-side projector for backings; deliberate divergences listed and pinned. The in-process oracle then stops copying the walker. |
| **Then — a remote SpiceDB adapter** | An `authzed-py` adapter; `WriteSchema` auto-push; the conformance suite becomes its cross-backend contract tests; SpiceDB Zookie translation; the projector grows from the test-side prototype. |
| **1.0.0 — Stable release** | Full docs, CI matrix green, stable audit/logging contracts, `select_related` compiler hook (or carved to 1.1). |
| **1.x** | `select_related` SQL compiler; bulk operations; `Meta.protected_fields` (descriptor-based field gating / true `"raise"` mode complementing [`read__<field>`](#field-level-read-gates-readfield)); PostgreSQL RLS defense-in-depth track. |

---

## Open questions

1. **Relationship table partitioning at scale.** Above ~100M rows, statements that read tuples can slow even with the indexes shipped. Worth designing a `(resource_type)` LIST partition scheme? **Lean: yes, post-1.0**, document the threshold and shipped migration helper.

2. **Swappable User dependency.** *Resolved.* `REBAC_USER_TYPE` (default `"auth/user"`) and `REBAC_GROUP_TYPE` name the subject types; a user model that declares its own `rebac_resource_type` wins, which `user_subject_type()` and the user branch of `to_subject_ref()` read first (§ Django model validation and stored identity references).

3. **Async ORM support.** *Resolved (0.11.x).* No separate async manager API is needed. Django implements every async `QuerySet` method (`aget` / `acount` / `aexists` / `afirst` / `aupdate` / `adelete` / `acreate` / `__aiter__` / `ain_bulk` / `aget_or_create` / …) as a `sync_to_async` wrapper around the sync method `RebacQuerySet` already overrides, so scoping is inherited and the `current_actor()` ContextVar carries into the worker thread — `await Post.objects.as_user(u).aget(...)` enforces with no extra code. The two methods that compute *without* routing through the sync `iterator` / `_fetch_all` path are overridden to re-apply scope: `aiterator()` (builds the row iterable directly) and `aggregate()` / `aaggregate()` (summarises the query without materialising rows). `bulk_create()` and `abulk_create()` preflight every proposed row through `check_new()` and stamp the queryset actor onto inserted instances. Actor-scoped conflict updates (`update_conflicts=True`) fail closed because a create grant cannot authorize changes to existing rows; use checked individual saves or explicit sudo for those upserts.

4. **Override layer precedence vs caveats.** When a `SchemaOverride` tightens a permission AND a caveat returns `CONDITIONAL`, what wins? Lean: tightening wins (security-fail-closed). Documented as a doctor warning.

5. **MCP authentication standardisation.** Tracked in [proposal 0004](./proposals/0004-mcp-tool-integration.md). As of May 2026, `ctx.request_context.meta` is the de facto channel for actor identity. If MCP adds a typed identity field in 2026/2027, the plugin should adopt it without a major bump.

6. **Per-tenant override scope.** Today `SchemaOverride` is global (one row applies to all tenants). For SaaS, we'll need a `tenant_id` column. Lean: ship 1.0 without it (single-tenant), add `REBAC_TENANT_RESOLVER` callable in 1.x driven by real demand.

7. **Web admin for the override layer.** v1.0 ships a Django admin form. A standalone admin SPA (separate optional package, `django-zed-rebac-admin`) could be more usable. Defer — gather user feedback first.

8. **Multi-database relationship resolution.** Relationship rows, scoped
models and backing-path models must share the operation's database alias,
because one statement joins them; `rebac.E015` rejects cross-database routing.
Querysets carry their alias into compiled reads, and what is decided after
their rows are fetched (the fields a reader sees, the rows a
`rebac_select_related()` joined) is decided on the alias each row was read
from. A queryset nested in another names no alias of its own: its field
gates are asked on the alias of the statement that holds it. Write owners
use their write alias throughout a gated write: an instance's save and
delete gates, their field gates, the gate on the rows a related change
reaches and the stored parents a new row is created under are all asked
there. What is asked about a stored row (`instance.check_access()`, the auth
backend's and the DRF permission's object checks, `check_permission` with an
instance) depends on the question. A read question (`read`, the model's
default read action or a `read__<field>` gate) is about the values in hand
and is asked on the alias they were read from. Any other question, including
an omitted action, is about what a write may do and is asked on the alias
the row's writes go to, which is its own unless a router sends its model's
writes elsewhere (a replica's row is asked about writing on the primary).
`row_alias(obj, action=None)` returns that alias. For a model instance with
no database or any other kind of object, it returns `None`, leaving routing
to the backend. The values a row was loaded with describe it on the alias they
were read from and on the alias that one's writes go to; a save to any other
compares with nothing, as does every later save of that instance. A refresh
from an alias that holds other data is decided there. Which aliases hold one
row's data is the router's word: `db_for_write` for the row as read from each.
A router that sends one instance to two aliases with different data, a tenant
switched between a load and a save, has its row compared across them. The
public
`check_access()` / `accessible()` / `check_new()` signatures name no alias
and use backend
routing. Candidate projection uses the write alias. Arbitrary cross-database
authorization remains unsupported; explicit alias handling is not a distributed
transaction or permission join.

9. **Query plans at scale.** Compiled statements have not been verified on PostgreSQL tables of tens of millions of rows. A trial on a consumer database is in progress ([proposal 0015](./proposals/0015-permissions-compiled-to-queries.md), gate G1). The shape under test is the one of [Statement shape](#statement-shape): a disjunction as a union of id sets.

10. **Recursion deeper than the bound.** Stored subject-set membership is followed to a fixed point. Every other recursive path is bounded by `REBAC_DEPTH_LIMIT`: a deployment with deeper chains raises it. Its finite CTEs carry the depth as a column, so a deeper bound adds no SQL there; the nested fallback pays one level of SQL per unit. A closure table for one recursive relation would remove the bound (proposal 0015 § 8); it is not planned.

11. **The write gates.** Decided: invariant 5d stays, and the owners apply it on the compiled predicate (proposal 0011, implemented in 0.42.0). Open: whether a type may name its write permission (`// rebac:write_permission=`, with `rebac.E020` for a type that has none), which proposal 0011 proposed and 0.42.0 does not ship; such a type refuses its backed-edge writes meanwhile.

12. **Ordering of grant changes and gated writes.** The gate on a column the policy reads locks the rows it compares; no gate locks the tuples or parent rows its decision reads, and a write that changes no such column takes no lock at all. Whether the library should offer a stronger ordering than the database's isolation level gives is open; lean: no, document the contract.

13. **Budgets.** There is no scale suite at the moment. Statement counts per save, SQL size and compile time per scope are quantities to measure before budgets are set.

---

## Appendix — what `django-zed-rebac` is not

- **Not a User model.** Use `django.contrib.auth.models.User` or any swappable `AUTH_USER_MODEL`.
- **Not an authentication system.** Use `django-allauth`, `dj-rest-auth`, `simple-jwt`, `python-social-auth`, or your own.
- **Not a session manager.** Django's session middleware is fine.
- **Not a multi-tenant database router.** Use `django-tenants` or `django-organizations`. `django-zed-rebac` is orthogonal — REBAC works within whatever tenant scope the project provides. (You CAN use `REBAC_TYPE_PREFIX = "tenant_acme/"` for soft-tenant scoping if rows-per-tenant fit in one DB.)
- **Not a GraphQL admin layer.** A future `django-zed-rebac-admin` package may add one; v1 ships a Django admin form for `SchemaOverride` and a CLI for `Relationship` introspection. Higher-level frameworks may layer their own admin surfaces on top.
- **Not an audit-log system.** A future `django-zed-rebac-audit` package may add one; v1 ships `PermissionAuditEvent` and emits structured logs.
- **Not a policy DSL** like Polar or Cedar. The schema language is SpiceDB's `.zed`, REBAC-first. ABAC fragments are expressed via caveats.

