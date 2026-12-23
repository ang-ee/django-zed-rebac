"""A queryset's scope as conditions on each of its rows (proposals 0020 and 0030).

The keys form uses the compiler's stored lookups inside its ordinary fenced
statement. It has a separate preflight and shares none of the correlated
form's condition cache. The correlated modes are described below.

The compiled scope of a list read is ``id IN (the ids the actor holds)``: the
statement builds every id the actor holds on the type, and only then meets the
caller's own conditions. For an actor with many grants reading a few rows that
is the wrong way round, and the database cannot turn it: the id set converts
each granted id to the model's key, and its size is estimated, not known.

With ``REBAC_ROW_SCOPE`` set to True, "always" or "named", the scope is written the other way: for each row
the caller's conditions select, does a grant reach it? Every part of the
permission becomes a condition on the row:

- a stored relation: ``EXISTS`` a live, uncaveated relationship row on this
  row's id that names the actor, or names a subject the same question holds
  for (a subject set, an arrow);
- a foreign-key backing: the column names the actor's row, or ``EXISTS`` the
  parent row with the parent's own conditions;
- a constant backing: the question at the fixed object, the same for every row.

The statement costs what the rows it reads cost, whatever the actor holds. It
is the worse form where the caller's conditions select many rows and the actor
holds few: each row is asked, where the id set would have named the few.
``"named"`` therefore uses it only where the queryset's own conditions bind its
primary key or one of its foreign keys to literal values, so the rows asked are
the rows named; ``True`` uses it for every read the policy allows.

The policy must be one the walk reads whole (``rebac.walk``): no recursion, no
caveated relation, plain integer keys, enforced single foreign keys; and no
expiring relation, whose instant the compiled scope binds once per statement.
Anything else, an override, an anonymous actor or an actor that is a subject
set, keeps the compiled scope.

Only the statement a queryset runs itself is written this way (``executing``).
A queryset embedded in another one, a combined query and the count, exists and
aggregate forms keep the compiled scope, whose single uncorrelated condition
Django can move between query levels; a condition that refers to its row
cannot be added to a query whose aliases are already settled.

The conditions carry the same fence as a compiled statement: they admit
nothing while the published policy revision is not the one they were built for.

So does a permission that is too large written this way. The compiled scope
names each id set once and selects from it wherever the policy reaches it; a
condition on a row cannot be named, so a permission that several others refer
to is written out at each use, and a deep policy grows with every level. Each
subquery is planned at every execution (measured on PostgreSQL 16, registry
layout: 0.3 to 0.4 ms each). Past ``_SUBQUERIES`` the compiled scope is kept.

**PostgreSQL's JIT must be off for these statements.** A statement of
correlated subqueries is estimated expensive, the JIT compiles every one of
them, and a 40-subquery scope over three rows took 6 s with ``jit = on`` (the
PostgreSQL default) against 2 ms of execution with it off. The library sets no
database option: the application does (``OPTIONS["options"] = "-c jit=off"``).

The conditions depend on the policy, the model, the action and the actor, not
on any row, so they are built once and kept (``_built``).
"""

from __future__ import annotations

import sqlite3
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter
from sys import maxsize
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast

from django.core.exceptions import EmptyResultSet, FieldError, FullResultSet
from django.db import connections, models
from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import In, IsNull, Lookup
from django.db.models.sql import Query
from django.db.models.sql.constants import LOUTER
from django.db.models.sql.where import WhereNode

from . import walk as walking
from ._id import integer_primary_key, model_identity_fields, resource_id_attr
from .actors import is_anonymous_actor
from .codec import _Conversion, identity_codec
from .compile import ctes
from .compile.predicate import (
    _BOUND,
    _FALSE,
    _TRUE,
    PROFILE_ANY,
    At,
    Bound,
    Compiler,
    _and,
    _not,
    _not_null,
    _one_level_out,
    _or,
    _Param,
    _PlannerBound,
    _StoredShape,
    _StoredUnion,
    _truth,
    is_false,
    is_true,
)
from .compile.program import CompileProgram
from .field_backing import (
    ResolvedFieldBacking,
    resolve_attribute_backing,
    resolve_const_backing,
    resolve_field_backing,
    resolve_lineage_backing,
)
from .resources import model_for_resource_type, model_for_subject_type, model_resource_type
from .schema.ast import (
    AllowedSubject,
    AttributeBinding,
    ConstBinding,
    Definition,
    FieldBinding,
    LineageBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    Permission,
    PermNil,
    PermRef,
    Relation,
    is_builtin_reference,
    member,
)
from .types import SubjectRef

if TYPE_CHECKING:
    from .compile.read import _Kept, _Operation, _Policy

Key = tuple[str, str]
type _Arrow = tuple[Key, str, Key]
type _TargetKey = tuple[Key, str]  # permission and projected identity attribute
type Column = models.Field[Any, Any]
type ParentTypes = tuple[tuple[str, str], ...]
type Origin = Literal["root", "candidates", "embedded", "other"]

# Correlated row conditions (proposal 0020).
_SUBQUERIES = 24
_NESTING = 8
# SQLite's default parameter ceiling.
_BINDS = 32_766
# Built conditions, by policy, model, action, actor and alias; ``None`` for a
# permission that keeps the compiled scope.
_built: OrderedDict[tuple[Any, ...], Q | None] = OrderedDict()
_BUILT_LIMIT = 1024
# Requests on other threads read and evict the same entries.
_lock = Lock()
# The query a queryset is about to run itself.
_executing: ContextVar[Any] = ContextVar("rebac_row_scope_executing", default=None)


@contextmanager
def executing(query: Any) -> Iterator[None]:
    """``query`` is scoped here to be run as its own statement, not embedded in another."""
    token = _executing.set(query)
    try:
        yield
    finally:
        _executing.reset(token)


class _TooLarge(Exception):
    """The permission written as row conditions passes ``_SUBQUERIES``."""


def mode() -> str:
    """``"always"``, ``"named"``, ``"keys"`` or empty for off."""
    from .conf import app_settings

    value = app_settings.REBAC_ROW_SCOPE
    if value is True or value == "always":
        return "always"
    if value == "keys":
        return "keys"
    return "named" if value == "named" else ""


def eligibility(
    origin: Origin = "other", *, writing: bool = False, subquery: bool = False
) -> tuple[str, Origin, str]:
    """Mode, effective origin and reason before this render's template lookup."""
    chosen = mode()
    if writing or origin not in ("root", "candidates", "embedded"):
        return chosen, "other", "origin"
    if subquery and origin == "root":
        origin = "embedded"
    return chosen, origin, "" if chosen == "keys" else "mode"


def predicate(
    query: Any, model: type[models.Model], actor: SubjectRef, action: str, using: str
) -> Q | None:
    """The scope of ``query`` as row conditions, or ``None`` to keep the compiled scope."""
    chosen = mode()
    if chosen in ("", "keys") or _executing.get() is not query or query.combined_queries:
        return None
    if chosen == "named" and not names_its_rows(query, model):
        return None
    return row_conditions(model, actor, action, using)


def names_its_rows(query: Any, model: type[models.Model]) -> bool:
    """Whether the query's own conditions bind its primary key or a foreign key to literals."""
    from .structural import bound_fields

    return any(
        field.primary_key or isinstance(field, models.ForeignKey)
        for field, _values in bound_fields(query, model)
    )


def explain(
    model: type[models.Model],
    actor: SubjectRef,
    action: str,
    using: str = "default",
    *,
    origin: Origin = "root",
) -> dict[str, Any]:
    """Whether ``action`` on ``model`` is written as row conditions for ``actor``, and if not, why.

    ``{"applies": bool, "subqueries": int | None, "blocked": [reasons]}``. For a
    test, a benchmark or a system check: it builds the conditions without keeping them.
    """
    from .backends import backend
    from .backends.local import LocalBackend

    local = backend()
    resource_type = model_resource_type(model)
    if mode() == "keys":
        from .compile.read import _policy

        _, effective, reason = eligibility(origin)
        policy = _policy(local)
        plan = _Plan()
        if not resource_type or (resource_type, action) not in policy.program.dependencies:
            reason = "no local policy for the action"
        elif not reason:
            plan = policy.row_plan((resource_type, action))
            if integer_primary_key(model, resource_id_attr(model)) is None:
                reason = "backing"
        return {
            "prediction": True,
            "origin": effective,
            "applies": not reason and not plan.obstacles,
            "subqueries": None,
            "blocked": [reason] if reason else list(plan.codes),
            "obstacles": [item.describe() for item in plan.obstacles],
            "delegations": [item.describe() for item in plan.delegations],
        }
    if not isinstance(local, LocalBackend) or not resource_type:
        return {"applies": False, "subqueries": None, "blocked": ["no local policy for the model"]}
    walk = walking._walk(local, actor, using, None)
    if walk is None:
        return {"applies": False, "subqueries": None, "blocked": ["the actor or an override"]}
    if walking._integer_identity(model) is None:
        return {
            "applies": False,
            "subqueries": None,
            "blocked": ["the model's key is not an integer"],
        }
    rows = _Rows(walk, limit=None)
    found = rows.holds((resource_type, action), _At(model, None), frozenset())
    size = None if found is None else rows._size(found)
    blocked = list(rows.blocked)
    if size is not None and size > _SUBQUERIES:
        blocked.append(f"{size} subqueries, past the limit of {_SUBQUERIES}")
    return {"applies": found is not None and not blocked, "subqueries": size, "blocked": blocked}


def row_conditions(
    model: type[models.Model], actor: SubjectRef, action: str, using: str
) -> Q | None:
    """The actor's ``action`` on ``model`` as a condition on each row; ``None`` where unreadable."""
    from .backends import backend
    from .backends.local import LocalBackend

    local = backend()
    resource_type = model_resource_type(model)
    if not isinstance(local, LocalBackend) or not resource_type:
        return None
    walk = walking._walk(local, actor, using, None)
    if walk is None or walking._integer_identity(model) is None:
        return None
    key = (walk.policy.key, walking._relationships(), model, action, actor, using, _SUBQUERIES)
    with _lock:
        if key in _built:
            _built.move_to_end(key)
            return _built[key]
    rows = _Rows(walk, limit=_SUBQUERIES)
    try:
        found = rows.holds((resource_type, action), _At(model, None), frozenset())
    except _TooLarge:
        found = None
    if found is not None:
        from .compile.read import _fence

        # Closed while the published revision is not this policy's, as a compiled statement is.
        fence = Q(Exists(_fence(walk.policy, backend=local, using=using, parametric=False)))
        found = Q(pk__in=[]) if is_false(found) else fence if is_true(found) else fence & found
    with _lock:
        _built[key] = found
        while len(_built) > _BUILT_LIMIT:
            _built.popitem(last=False)
    return found


def _joined_path(field: ResolvedFieldBacking) -> bool:
    """The keys form can isolate a path that the column-only walk cannot read."""
    return field.generic is None and (
        "__" in field.path
        or not isinstance(field.field, models.ForeignKey)
        or not field.single_valued
    )


# First refusal at dispatch. The plan retains every cause, including
# several obstacles on the same policy key.
_REASONS = ("exclusion", "recursion", "caveat", "expiry", "override", "subject-shape", "backing")


@dataclass(frozen=True, order=True, slots=True)
class _Obstacle:
    code: str
    key: Key
    cause: str = ""

    def describe(self) -> dict[str, str]:
        result = {"code": self.code, "key": "#".join(self.key)}
        if self.cause:
            result["cause"] = self.cause
        return result

    @property
    def delegable(self) -> bool:
        return self.code in ("exclusion", "recursion") or self.cause in ("attribute", "lineage")


@dataclass(frozen=True, order=True, slots=True)
class _Delegation:
    key: Key
    relation: str
    target: Key
    obstacles: tuple[_Obstacle, ...]

    def describe(self) -> dict[str, Any]:
        return {
            "key": "#".join(self.key),
            "relation": self.relation,
            "target": "#".join(self.target),
            "obstacles": [item.describe() for item in self.obstacles],
        }


@dataclass(frozen=True, slots=True)
class _Plan:
    obstacles: tuple[_Obstacle, ...] = ()
    delegations: tuple[_Delegation, ...] = ()

    @property
    def reason(self) -> str | None:
        return self.obstacles[0].code if self.obstacles else None

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.code for item in self.obstacles))


def _row_flag(program: CompileProgram, key: Key, expr: PermBinOp, tags: set[int]) -> bool:
    """The excluded flag must test this one row and depend only on actor shape."""
    arrow = expr.right
    if not isinstance(arrow, PermArrow) or id(expr) in tags or id(arrow) in tags:
        return False
    definition = program.schema.get_definition(key[0])
    assert definition is not None
    flag = member(definition, arrow.via)
    if (
        not isinstance(flag, Relation)
        or not isinstance(flag.backing, ConstBinding)
        or not flag.backing.filters
        or flag.with_expiration
        or flag.allowed_subjects != (AllowedSubject(key[0]),)
    ):
        return False
    # A missing model already blocks this relation as unresolved. On a
    # resolved model the anti-join excludes every occurrence of an identity
    # if any row with that identity matches.
    model = model_for_resource_type(key[0])
    if model is not None:
        identity, _ = model_identity_fields(model, resource_id_attr(model))
        if not identity.unique or identity.null:
            return False
    for target in program.reachable((key[0], arrow.target)):
        permission = member(definition, target[1])
        if not isinstance(permission, Permission) or target in program.alias_cycles:
            return False
        pending = [permission.expression]
        while pending:
            part = pending.pop()
            if id(part) in tags or isinstance(part, PermArrow):
                return False
            if isinstance(part, PermBinOp):
                if part.op == "-":
                    return False
                pending.extend((part.left, part.right))
    return True


def _backing_cause(
    definition: Definition, relation: Relation, *, actor_column: bool, fixed: bool
) -> str:
    backing = relation.backing
    if isinstance(backing, LineageBinding):
        return "lineage" if resolve_lineage_backing(definition, relation) else "unresolved"
    if isinstance(backing, AttributeBinding):
        if resolve_attribute_backing(definition, relation) is None:
            return "unresolved"
        return "" if fixed else "attribute"
    if isinstance(backing, ConstBinding):
        return "" if resolve_const_backing(definition, relation) else "unresolved"
    if not isinstance(backing, FieldBinding) or not walking.backing_obstacle(
        definition, relation, actor_column=actor_column
    ):
        return ""
    arms = resolve_field_backing(definition, relation)
    if not arms:
        return "unresolved"
    if all(arm.generic is not None for arm in arms):
        # Resolution checks every declared arm against the pointer.
        if walking._integer_identity(arms[0].source_model) is None or any(
            walking._integer_identity(arm.target_model, arm.target_id_attr) is None for arm in arms
        ):
            return "key"
    elif (
        len(arms) != 1
        or not _joined_path(arms[0])
        or walking._integer_identity(arms[0].source_model) is None
        or walking._integer_identity(
            arms[0].target_model, arms[0].target_id_attr if actor_column else None
        )
        is None
    ):
        return "key"
    return ""


def _policy_plan(program: CompileProgram, root: Key) -> _Plan:
    """Split the original graph only at eligible field arrows, then decide deepest first.

    Each piece starts on a model row. The walk inside it distinguishes a
    reference reached in different positions, including the same permission
    reached inside and outside an intersection. No reader choices enter.
    """
    reach = program.reachable(root)
    vias = {via for key in reach for via in program.via_dependencies.get(key, ())}
    tagged = program.tagged
    tags = tagged.arms.keys() | tagged.sites.keys() if tagged else set()
    recursive = program.recursive | program.alias_cycles
    pieces: dict[Key, tuple[set[_Obstacle], set[_Arrow]]] = {}
    order: TopologicalSorter[Key] = TopologicalSorter()
    starts = [root]
    while starts:
        start = starts.pop()
        if start in pieces:
            continue
        obstacles: set[_Obstacle] = set()
        arrows: set[_Arrow] = set()
        todo = [(start, "row", True)]
        seen: set[tuple[Key, str, bool]] = set()
        while todo:
            key, position, positive = todo.pop()
            if key in recursive:
                # Inspect the entire component for obstacles, never for cuts.
                obstacles.add(_Obstacle("recursion", key))
                positive = False
            if (key, position, positive) in seen:
                continue
            seen.add((key, position, positive))
            definition = program.schema.get_definition(key[0])
            if definition is None:
                continue
            found = member(definition, key[1])
            if isinstance(found, Relation):
                cause = _backing_cause(
                    definition, found, actor_column=key not in vias, fixed=position == "fixed"
                )
                if cause:
                    obstacles.add(_Obstacle("backing", key, cause))
                if found.with_expiration:
                    obstacles.add(_Obstacle("expiry", key))
                for allowed in found.allowed_subjects:
                    if allowed.with_caveat:
                        obstacles.add(_Obstacle("caveat", key))
                    if isinstance(found.backing, (FieldBinding, ConstBinding)) and (
                        allowed.wildcard or allowed.id or allowed.relation
                    ):
                        obstacles.add(_Obstacle("subject-shape", key))
                    if not allowed.relation:
                        continue
                    child = allowed.type, allowed.relation
                    todo.append((child, "fixed" if position == "fixed" else "wire", positive))
                    owner = program.schema.get_definition(allowed.type)
                    nested = member(owner, allowed.relation) if owner else None
                    if (
                        allowed.id
                        or allowed.wildcard
                        or not isinstance(nested, Relation)
                        or nested.backing is not None
                        # A third consecutive subject-set edge is unsupported.
                        or any(
                            program.dependencies.get(dep.target)
                            for dep in program.dependencies.get(child, ())
                        )
                    ):
                        obstacles.add(_Obstacle("subject-shape", key))
                continue
            if found is None:
                continue
            pending = [(found.expression, positive, False)]
            while pending:
                expr, eligible, inside_subtraction = pending.pop()
                if id(expr) in tags:
                    obstacles.add(_Obstacle("override", key))
                    eligible = False
                if isinstance(expr, PermBinOp):
                    if expr.op == "-":
                        if (
                            position != "row"
                            or inside_subtraction
                            or not _row_flag(program, key, expr, tags)
                        ):
                            obstacles.add(_Obstacle("exclusion", key))
                            eligible = False
                        pending.append((expr.left, eligible, True))
                        pending.append((expr.right, False, True))
                    else:
                        for part in (expr.left, expr.right):
                            pending.append((part, eligible and expr.op == "+", inside_subtraction))
                elif isinstance(expr, PermRef) and not is_builtin_reference(expr.name):
                    todo.append(((key[0], expr.name), position, eligible))
                elif isinstance(expr, PermArrow):
                    via = member(definition, expr.via)
                    if not isinstance(via, Relation):
                        continue
                    relation = key[0], expr.via
                    # Inspect the relation on the source side even if its
                    # target can later be cut. Its own obstacles stay here.
                    todo.append((relation, position, eligible))
                    fixed = position == "fixed" or isinstance(via.backing, ConstBinding)
                    field = isinstance(via.backing, FieldBinding)
                    for subject in via.allowed_subjects:
                        target = subject.type, expr.target
                        if subject.id or subject.wildcard or subject.relation:
                            obstacles.add(_Obstacle("subject-shape", relation))
                        if field and eligible and not fixed:
                            arrows.add((key, expr.via, target))
                        else:
                            child_position = "fixed" if fixed else "row" if field else "wire"
                            todo.append((target, child_position, eligible and not fixed))
        pieces[start] = obstacles, arrows
        targets = [target for _, _, target in sorted(arrows)]
        order.add(start, *targets)
        starts.extend(targets)

    plans: dict[Key, _Plan] = {}
    for start in order.static_order():
        obstacles, arrows = pieces[start]
        blocked = {o.key for o in obstacles}
        cuts: set[_Delegation] = set()
        for key, relation_name, target in sorted(arrows):
            child_plan = plans[target]
            if (
                (key[0], relation_name) not in blocked
                and child_plan.obstacles
                and all(o.delegable for o in child_plan.obstacles)
            ):
                all_causes = set(child_plan.obstacles)
                for cut in child_plan.delegations:
                    all_causes.update(cut.obstacles)
                cuts.add(_Delegation(key, relation_name, target, _ordered(all_causes)))
            else:
                obstacles.update(child_plan.obstacles)
                cuts.update(child_plan.delegations)
        plans[start] = _Plan(_ordered(obstacles), tuple(sorted(cuts)))
    return plans[root]


def _ordered(obstacles: set[_Obstacle]) -> tuple[_Obstacle, ...]:
    return tuple(sorted(obstacles, key=lambda o: (_REASONS.index(o.code), o.key, o.cause)))


def _operation_reach(
    policy: _Policy,
    key: Key,
    model: type[models.Model],
    actor: SubjectRef,
    using: str,
    alias: str,
    *,
    contextual: bool = False,
) -> tuple[str, frozenset[Key]]:
    """Check policy and operation restrictions without reading any grants."""
    obstacle = policy.row_plan(key).reason
    if using != alias or walking._relationships().objects.db != alias:
        return "alias", frozenset()
    if actor.optional_relation or not actor.subject_id or is_anonymous_actor(actor):
        return "subject-shape", frozenset()
    if contextual:
        return "caveat", frozenset()
    if obstacle:
        return obstacle, frozenset()
    # _model_at stores the scalar on At.key. Only the model tells us
    # whether the statement reads it through its own primary key.
    if integer_primary_key(model, resource_id_attr(model)) is None:
        return "backing", frozenset()

    if key not in policy.row_reach:
        reach = policy.program.reachable(key)
        cuts = frozenset(point.target for point in policy.row_plan(key).delegations)
        lowered = policy.program.reachable(key, stop=cuts) if cuts else reach
        subjects: list[str] = []
        columns: set[Column] = set()
        for type_, name in sorted(reach):
            definition = policy.schema.get_definition(type_)
            if definition is None:
                continue
            relation = member(definition, name)
            if not isinstance(relation, Relation) or not isinstance(
                relation.backing, (FieldBinding, AttributeBinding)
            ):
                continue
            subjects.extend(subject.type for subject in relation.allowed_subjects)
            if (type_, name) in lowered and isinstance(relation.backing, FieldBinding):
                fields = resolve_field_backing(definition, relation)
                if fields:
                    policy.fields[type_, name] = fields
                for field in fields:
                    if field.generic is not None:
                        columns.add(field.type_column)
        profile_keys = reach | {(PROFILE_ANY, name) for _, name in reach}
        policy.row_reach[key] = reach, tuple(subjects), frozenset(columns), lowered, profile_keys
    reach, routes, _, _, _ = policy.row_reach[key]
    for subject_type in routes:
        target = model_for_subject_type(subject_type)
        if target is not None and target[0]._base_manager.db != alias:
            return "alias", frozenset()
    return "", reach


class _Size(NamedTuple):
    selects: int = 0
    depth: int = 0
    binds: int = 0
    named: int = 0
    placed: int = 0
    cursors: int = 0
    nesting: int = 0
    height: int = 0
    compound_terms: int = 0

    def description(
        self, *, distinct: int = 0, delegated_definitions: int = 0, delegated_references: int = 0
    ) -> dict[str, Any]:
        return dict(
            **self._asdict(),
            distinct=distinct,
            delegated_definitions=delegated_definitions,
            delegated_references=delegated_references,
            refused_by=None,
        )

    def first_over(self, limits: _Size) -> str | None:
        return next(
            (
                name
                for name, value, ceiling in zip(self._fields, self, limits, strict=True)
                if value > ceiling
            ),
            None,
        )

    def exceeds(self, limits: _Size) -> bool:
        return any(value > maximum for value, maximum in zip(self, limits, strict=True))


# Structural limits for both layouts. _Keys.limits applies the connection's
# ceilings and the assembler's placement rules to this row.
_UNMEASURED = _Size(selects=24, depth=8, binds=_BINDS)
_KEY_LIMITS = {
    "postgresql": _Size(selects=512, depth=16, binds=_BINDS),
    "sqlite": _Size(selects=512, depth=16, binds=_BINDS),
    "mysql": _UNMEASURED,
}


def _preflight(
    operation: _Operation,
    model: type[models.Model],
    key: Key,
    at: At,
    *,
    alias: str,
    origin: Origin,
    slots: int | None,
    reference: Callable[[], Compiler],
    candidate_probe: bool,
    probe: bool = True,
    candidate_types_read: bool = False,
    refused: dict[str, Any] | None = None,
    lookup: Callable[[tuple[Any, ...], _Size], tuple[str, _Kept | bool | None]] | None = None,
) -> tuple[str, _Keys | _Kept | bool | None]:
    """Recheck eligibility even on a hit. Never compile a trial fallback."""
    policy = operation.policy
    reason, reach = _operation_reach(
        policy,
        key,
        model,
        operation.actor,
        operation.using,
        alias,
        contextual=operation.context is not None,
    )
    if reason:
        return reason, None

    # Neither a concrete key nor a broad name outside the reach affects
    # this statement. The current ceilings govern reuse, not its identity.
    profile = operation.profile
    _, _, columns, lowered, profile_keys = policy.row_reach[key]
    projected = profile.intersection(profile_keys) if profile is not None else None
    grants = operation.grants if origin in ("root", "candidates") else None
    known = grants.kinds if grants is not None else {}
    observations = (
        operation.present_types(columns)
        if columns and probe and origin in ("root", "candidates")
        else {}
    )
    # Unanswered columns can match an earlier refusal. A kept success
    # contains only actual observations. Refine only lookups outside cuts.
    limits = _Keys.limits(alias)
    if lookup is not None:
        previous = tuple((pair, known[pair]) for pair in sorted(lowered.intersection(known)))
        reason, kept = lookup(
            (projected, previous, candidate_types_read, frozenset(observations.items())),
            limits,
        )
        if reason or kept is not None:
            return reason, kept

    # Fence pk and revision, one more operand for a manual revision, two
    # per deadline and the SELECT literal of EXISTS around a nonconstant gate.
    binds = 2 + int(operation.backend._schema_is_manual) + 2 * len(policy.fence)
    # Django tests a Boolean filter against True on non-native backends.
    # The candidate CASE uses the expression directly in WHEN.
    if origin != "candidates" and not connections[alias].features.has_native_boolean_field:
        binds += 1

    def oversized(plan: _Keys) -> bool:
        extra = 0 if is_true(plan.root) else 1 + (slots or 0) + int(candidate_probe)
        return plan.too_large(
            model, binds + extra, limits, slots=slots, complete=refused is not None
        )

    def size_refusal(plan: _Keys) -> tuple[str, None]:
        if refused is not None:
            refused.update(plan.description())
            refused["refused_by"] = plan.size.first_over(limits) or "expansion"
        return "size", None

    # Discover direct lookups through the actual descent, after selections.
    # An arrow source and the inside of a fixed target do not ask a question.
    compiler = reference()
    points = policy.row_plan(key).delegations
    sizing = _Targets(reference, points) if points else None

    def build(present: dict[Column, ParentTypes | None]) -> tuple[_Keys, set[Key]]:
        plan = _Keys(compiler, key, at, present=present, typed=candidate_types_read, sizing=sizing)
        questions = plan.questions if grants is not None else set()
        if questions.isdisjoint(known):
            return plan, questions
        # Only stored lookup descriptions see the exact profile. The reference
        # compiler builds whole predicates and owns all registered sets.
        assert grants is not None
        descriptions = reference()
        descriptions.profile = frozenset(
            pair
            for pair in reach
            if pair in grants.keys
            or (
                (PROFILE_ANY, pair[1]) in grants.keys
                and (pair not in questions or known.get(pair, True))
            )
        )
        return _Keys(
            compiler,
            key,
            at,
            descriptions,
            present=present,
            typed=candidate_types_read,
            sizing=sizing,
        ), questions

    # Answers from earlier scopes are free. Charge unknown arms in full
    # before spending a statement, including for the optional point attempt.
    while True:
        keys, questions = build(observations)
        large = oversized(keys)
        pending = keys.pending_column()
        if pending is None:
            if large:
                return size_refusal(keys)
            break
        if large:
            # If even removing every unobserved type cannot make this
            # scope fit, size is independent of presence. Ask nothing.
            smallest, _ = build({col: values or () for col, values in observations.items()})
            if limits.selects < 2 or limits.depth < 1 or oversized(smallest):
                return size_refusal(keys)
        # Visit the enclosing pointer first. Its answer can eliminate a
        # nested column entirely. Neither compiler gets these observations.
        observations.pop(pending)
        observations.update(operation.present_types((pending,), probe=True))
    if probe and grants is not None and not questions <= known.keys():
        grants.probe(operation, questions)
        if questions <= known.keys():
            narrowed, _ = build(observations)
            # Regrouping a union must not force a fallback after the probe.
            if not oversized(narrowed):
                keys = narrowed
    if sizing is not None:
        # No compiler, queryset or measurement text escapes preflight.
        keys._sizing = None
    keys.inputs = (
        projected,
        tuple((pair, known.get(pair)) for pair in sorted(questions)),
        candidate_types_read,
        frozenset(keys.applied.items()),
    )
    return "", keys


@dataclass(slots=True)
class _Target:
    field: ResolvedFieldBacking
    visits: dict[Key, int]

    def ids(self, compiler: Compiler, key: Key) -> models.QuerySet[Any] | Q | bool:
        assert self.visits and not compiler._path(key, self.visits)
        assert not compiler._negated and not compiler._converging and not compiler._inline_target
        assert not compiler._wildcard_constraint
        return compiler._target_ids(
            *key, self.field.target_model, self.field.target_id_attr, Bound.LOWER, self.visits, True
        )


class _Targets:
    """One disposable reference compiler across this render's descriptions."""

    def __init__(self, reference: Callable[[], Compiler], points: tuple[_Delegation, ...]) -> None:
        self.reference = reference
        self.cuts = {(point.key[0], point.relation, point.target) for point in points}
        self.compiler: Compiler | None = None
        self.targets: dict[_TargetKey, _Target] = {}
        self.projections: dict[_TargetKey, tuple[str, int, Query] | Q] = {}

    def describe(self, key: Key, field: ResolvedFieldBacking, visits: dict[Key, int]) -> _TargetKey:
        projected = key, field.target_id_attr
        if projected not in self.targets:
            if self.compiler is None:
                self.compiler = self.reference()
                # Height uses the real ORM trees. Discovery below also
                # inspects which predicates this compiler actually reached.
                self.compiler._sizing = True
            target = _Target(field, visits)
            projection: tuple[str, int, Query] | Q = _FALSE
            with ctes.isolated():
                answer = target.ids(self.compiler, key)
                if isinstance(answer, models.QuerySet):
                    try:
                        sql, params = ctes.id_sql(answer.query, self.compiler.using)
                    except EmptyResultSet:
                        pass
                    else:
                        projection = sql, len(params), answer.query
                elif isinstance(answer, Q):
                    assert answer is _BOUND
                    projection = answer
                else:
                    projection = _truth(answer)
            self.projections[projected] = projection
            self.targets[projected] = target
        return projected


class _Keys:
    """One render's key predicates, before any SQL or id-set registration.

    Each marker stands for a stored lookup or a backed condition. A source
    is needed when a column or filter belongs to a row below the current
    one. Django substitutes the children before each enclosing lookup.
    """

    def __init__(
        self,
        compiler: Compiler,
        key: Key,
        at: At,
        descriptions: Compiler | None = None,
        *,
        present: dict[Column, ParentTypes | None] | None = None,
        typed: bool = False,
        sizing: _Targets | None = None,
    ) -> None:
        self.compiler = compiler
        self._sizing = sizing
        self._delegated: dict[F, tuple[_TargetKey, str]] = {}
        self._targets: dict[_TargetKey, _Target] = {}
        self._direct: dict[F, tuple[F, ...]] = {}
        self._joins: dict[F, int] = {}
        self._filter_cost: dict[F, int] = {}
        self._present = present or {}
        self._typed = typed
        self.applied: dict[Column, ParentTypes] = {}
        self._pending: dict[F, Column] = {}
        self._descriptions = descriptions or compiler
        self.questions: set[Key] = set()
        self.inputs: tuple[Any, ...] = ()
        self.size = _Size()
        self._visits: dict[Key, int] = {}
        self._terms: dict[tuple[Key, At, str | None, bool], Q] = {}
        self._lookups: dict[F, _StoredShape | Q] = {}
        self._groups: dict[F, _StoredUnion] = {}
        self._witnesses: dict[Key | tuple[str, str, str], F] = {}
        self._named_witnesses: dict[F, models.QuerySet[Any]] = {}
        self._sources: dict[F, tuple[At, type[models.Model]]] = {}
        self._local_rows: dict[F, type[models.Model]] = {}
        self._local_binds: dict[F, int] = {}
        # Actor arms keep their source ids. Arrow arms keep the target's
        # projection to constrain once its child predicates have been emitted.
        self._paths: dict[
            F, tuple[ResolvedFieldBacking, tuple[Key, ...], models.QuerySet[Any]]
        ] = {}
        self._generic_guards: dict[F, Q] = {}
        self._columns: dict[F, tuple[ResolvedFieldBacking, Key, At]] = {}
        self._target_uses: Counter[tuple[Key, ...]] = Counter()
        self._labels: dict[F, tuple[tuple[str, str], ...]] = {}
        self._uses: Counter[F] = Counter()
        self._shared: dict[F, F] = {}
        self._wire_sets: set[F] = set()
        # Inside an exclusion's flag every arm stays exact, a covered one too.
        self._excluding = 0
        self.root = self._holds(key, at)

        if self._delegated:
            # Only now have we seen every cut. A direct key can precede the
            # arm that already selects its target, including when pruning
            # leaves just an actor column. Reuse the reference projection
            # at the original visits, never a predicate from another profile.
            assert sizing is not None and sizing.compiler is not None
            reference = sizing.compiler
            definitions = set(reference._id_sets)
            for ref in (*self._columns, *self._paths):
                if ref in self._columns:
                    field, asked, _ = self._columns[ref]
                else:
                    field, questions, _ = self._paths[ref]
                    if len(questions) != 1 or field.generic is None:
                        continue
                    asked = questions[0]
                projected = asked, field.target_id_attr
                candidate = self._targets.get(projected)
                if candidate is None:
                    continue
                _, scalar = model_identity_fields(field.target_model, field.target_id_attr)
                row = At(asked[0], F(field.target_id_attr), scalar, True)
                visits = candidate.visits
                memo = reference._memo_key(asked, row, Bound.LOWER, visits, True)
                if (
                    memo not in reference._memo
                    or reference._path(asked, visits)
                    or reference.witnessed.intersection(reference.program.inherited_targets(asked))
                    or not reference.program.reachable(asked).isdisjoint(self.questions)
                ):
                    continue
                # A memoized predicate alone need not have a named row set
                # (e.g. a relation used in a union). Don't introduce a new
                # target SELECT for it. Its stored leaves can still share.
                existing = sizing.projections[sizing.describe(asked, field, visits)]
                if isinstance(existing, Q) or existing[2].base_table not in definitions:
                    continue
                marker = F(f"_rebac_lookup_{len(self._lookups)}")
                self._lookups[marker] = _TRUE
                self._labels[marker] = ()
                if ref in self._columns:
                    del self._columns[ref]
                    self._delegated[marker] = projected, field.target_values_path()
                    self._lookups[ref] = Q(**field.filters) & Q(marker)
                else:
                    self._delegated[marker] = projected, field.target_id_attr
                    self._lookups[ref] = Q(marker)
                self._labels[ref] = tuple((kind, "kept:delegated") for kind, _ in self._labels[ref])
            # Retain only the descriptions used for emission. A pure
            # delegated arm already selects existing rows. A mixed
            # disjunction still filters the ordinary target projection.
            self._targets = {p: sizing.targets[p] for p, _ in self._delegated.values()}
            for ref in self._paths:
                child = self._lookups[ref]
                if (
                    isinstance(child, Q)
                    and child.children
                    and all(
                        isinstance(part, F) and part in self._delegated for part in child.children
                    )
                ):
                    self._direct[ref] = tuple(cast(list[F], child.children))
        # The same target may also be reached by a single FK. Share the
        # path's target rows in either traversal order, retaining the FK's
        # own filters and nullable-column guard. A lone FK keeps its shortcut.
        joined = {
            asked[0]: (self._lookups[ref], projection)
            for ref, (_, asked, projection) in self._paths.items()
            if len(asked) == 1 and ref not in self._direct
        }
        # Several incoming columns can ask the same compound question.
        # Keep its conjunction together on the target row. Naming each leaf
        # separately would still repeat the fixed check at every reference.
        for field, asked, remote in self._columns.values():
            row = At(asked[0], F(field.target_id_attr), remote.key, True)
            body = self._terms.get((asked, row, None, False))
            if body is not None and asked not in joined:
                projection = (
                    field.target_model._base_manager.using(compiler.using)
                    .order_by()
                    .values(field.target_id_attr)
                )
                joined[asked] = body, projection
        self._mixed = False
        for column, (field, asked, remote) in self._columns.items():
            if asked not in joined:
                continue
            child, projection = joined[asked]
            self._mixed = True
            ref = F(f"_rebac_lookup_{len(self._lookups)}")
            self._lookups[ref] = child
            self._labels[ref] = ()
            self._sources[ref] = remote, field.target_model
            self._paths[ref] = field, (asked,), projection
            self._local_binds[ref] = 0
            self._lookups[column] = Q(**field.filters) & Q(ref)

    @property
    def unanchored(self) -> bool:
        return not self._uses.keys().isdisjoint(self._generic_guards)

    def pending_column(self) -> Column | None:
        """Sizing discovers the surviving arms, outermost first."""
        if self._pending:
            for ref in self._uses:
                if ref in self._pending:
                    return self._pending[ref]
        return None

    @property
    def arms(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            arm for ref in self._uses if ref not in self._shared for arm in self._labels[ref]
        )

    def _witness(self, question: Key | tuple[str, str, str], predicate: Q) -> Q:
        """Only the live recheck is independent of the incoming link."""
        if is_true(predicate) or is_false(predicate) or predicate is _BOUND:
            return predicate
        inherited = question if len(question) == 2 else None
        if len(question) == 2:
            # Different inherited permissions can select the same single
            # fixed arrow. Its live predicate is independent of both links.
            arms = self.compiler.constant_arms(question)
            if len(arms) == 1 and isinstance(arrow := arms[0], PermArrow):
                definition = self.compiler.schema.get_definition(question[0])
                assert definition is not None
                relation = member(definition, arrow.via)
                assert isinstance(relation, Relation)
                key = definition.resource_type, relation.name
                fixed = self.compiler._constants.get(key) or resolve_const_backing(
                    definition, relation
                )
                assert fixed is not None and not fixed.filters
                self.compiler._constants[key] = fixed
                question = (fixed.target_resource_type, arrow.target, fixed.target_id)
        if question not in self._witnesses:
            ref = self._witnesses[question] = F(f"_rebac_lookup_{len(self._lookups)}")
            self._lookups[ref] = predicate
            self._labels[ref] = ()
        ref = self._witnesses[question]
        if inherited:
            label = (f"{inherited[0]}#{inherited[1]}", "kept:witness")
            if label not in self._labels[ref]:
                self._labels[ref] += (label,)
        return Q(ref)

    def _holds(self, key: Key, at: At, target: str | None = None, *, exclude: bool = False) -> Q:
        memo = (key, at, target, exclude)
        if memo in self._terms:
            return self._terms[memo]
        definition = self.compiler.schema.get_definition(key[0])
        if definition is None:
            return _FALSE
        found = member(definition, key[1])
        # An arrow follows its relation without entering the relation
        # key. A direct reference enters the key before the same hop.
        outer = self._visits
        if target is None:
            entered = self.compiler._enter(key, outer)
            assert entered is not None
            self._visits = entered
        if isinstance(found, Relation):
            self._visits = self.compiler._follow(self._visits)
        if target is None and key in self.compiler.witnessed:
            result = self._witness(key, self.compiler.constant(key, inline=True))
            if not at.row and at.key is not None:
                result = _and(_not_null(at.ref), result)
        elif isinstance(found, Relation) and found.backing is not None:
            result = self._backed(definition, found, at, target, exclude=exclude)
        elif isinstance(found, Relation):
            result = self._stored(definition, found, at, target)
        elif found is None or target is not None:
            result = _FALSE
        else:
            result = self._expression(definition, found.expression, at)
        self._visits = outer
        self._terms[memo] = result
        return result

    def _child(
        self, source: str, field: ResolvedFieldBacking, target: str, remote: At
    ) -> tuple[Q, bool]:
        key = (remote.resource_type, target)
        if key in self.compiler.covered and not self._excluding:
            # A covered target in positive position holds outright: the arm
            # is its link's existence test (``Compiler._covers``).
            return _TRUE, False
        sizing = self._sizing
        if sizing is None or key in self.compiler.witnessed:
            return self._holds(key, remote), False
        if (source, field.relation.name, key) not in sizing.cuts:
            child = self._holds(key, remote)
            # Keep the incoming visits until the other arms have been
            # described. Never replace a present-type choice with a set
            # computed without it.
            if (
                not self._present
                and (not remote.row or field.generic is not None)
                and not is_false(child)
                and not is_true(child)
                and child is not _BOUND
            ):
                self._targets.setdefault((key, field.target_id_attr), _Target(field, self._visits))
            return child, False
        projected = sizing.describe(key, field, self._visits)
        projection = sizing.projections[projected]
        if isinstance(projection, Q):
            return projection, False
        ref = F(f"_rebac_lookup_{len(self._lookups)}")
        self._lookups[ref] = _TRUE
        self._labels[ref] = ()
        self._delegated[ref] = (
            projected,
            field.target_id_attr if remote.row else field.target_values_path(),
        )
        return Q(ref), True

    def _backed(
        self,
        definition: Definition,
        relation: Relation,
        at: At,
        target: str | None,
        *,
        exclude: bool = False,
    ) -> Q:
        label = "needed"
        sizing = None
        forward = None
        key = definition.resource_type, relation.name
        if isinstance(relation.backing, FieldBinding):
            fields = self.compiler._fields.get(key) or resolve_field_backing(definition, relation)
            if fields[0].generic is not None:
                return _or(*(self._generic(field, at, target) for field in fields))
            (field,) = fields
            model, filters = field.source_model, field.filters
            if _joined_path(field):
                using = self.compiler.using
                remote_model, identity = field.target_model, field.target_id_attr
                name = field.allowed.type
                projection: models.QuerySet[Any]
                # Only the target's own row sees the child condition. No
                # expression crosses the join from source to target.
                if target is None:
                    if (
                        self.compiler._subject_rows(
                            name, None, remote_model, identity, Bound.LOWER, {}, False
                        )
                        is False
                    ):
                        return _FALSE
                    child = _TRUE
                    asked = None
                    source = field.queryset(
                        using=using, target_operand=self.compiler._native(remote_model, identity)
                    )
                    projection = source.order_by().values(field.source_id_attr)
                    local_ids = projection
                else:
                    asked = (name, target)
                    _, key_field = model_identity_fields(remote_model, identity)
                    child, delegated = self._child(
                        at.resource_type, field, target, At(name, F(identity), key_field, True)
                    )
                    if delegated:
                        label = "kept:delegated"
                    if child is _BOUND:
                        return self.compiler._bounded(at)
                    if is_false(child):
                        return _FALSE
                    # Size just the source join, with the same target lookup
                    # but no child binds. The expanded walk counts the child.
                    projection = (
                        remote_model._base_manager.using(using)
                        .order_by()
                        .values_list(identity, flat=True)
                    )
                    source = field.queryset(using=using, target_ids=projection)
                    local_ids = source.order_by().values(field.source_id_attr)
                try:
                    source_sql, params = local_ids.query.get_compiler(using=using).as_sql()
                except EmptyResultSet:
                    return _FALSE
                ref = F(f"_rebac_lookup_{len(self._lookups)}")
                self._lookups[ref] = child
                self._sources[ref] = at, model
                self._paths[ref] = field, (asked,) if asked else (), projection
                self._local_binds[ref] = len(params)
                self._joins[ref] = source_sql.count(" JOIN ")
                kind = f"{definition.resource_type}#{relation.name}" + (
                    f"->{target}" if target else ""
                )
                self._labels[ref] = ((kind, label),)
                return Q(ref)
            if target is None:
                # Keep the compiler's type check, canonical-id test and
                # native actor operand together. The column belongs to model.
                condition = self.compiler._field_relation(
                    field, replace(at, row=True), Bound.LOWER, {}, None, False
                )
            else:
                column = field.target_values_path()
                _, scalar = model_identity_fields(field.target_model, field.target_id_attr)
                remote = At(field.allowed.type, F(column), scalar, False)
                condition, delegated = self._child(at.resource_type, field, target, remote)
                if delegated:
                    label = "kept:delegated"
                if condition is _BOUND:
                    return self.compiler._bounded(at)
                if is_true(condition):
                    condition = Q(**{f"{column}__isnull": False})
                elif not delegated:
                    forward = field, (remote.resource_type, target), remote
                    if any(asked == forward[1] for _, asked, _ in self._columns.values()) and any(
                        isinstance(part, Q) for part in condition.children
                    ):
                        self._holds(
                            forward[1],
                            At(remote.resource_type, F(field.target_id_attr), scalar, True),
                        )
                if filters:
                    condition = _and(Q(**filters), condition)
        else:
            assert isinstance(relation.backing, ConstBinding)
            fixed = self.compiler._constants.get(key) or resolve_const_backing(definition, relation)
            assert fixed is not None
            self.compiler._constants[key] = fixed
            model, filters = fixed.source_model, fixed.filters
            if target is None:
                condition = self.compiler._const_relation(
                    fixed, replace(at, row=True), Bound.LOWER, {}, None, False
                )
            else:
                # A row flag is in negative position. Only a granting arrow
                # may fold on a negative reach answer.
                if not exclude:
                    absent = self.compiler._pinned_absence(fixed, at, Bound.LOWER, target)
                    if absent is not None:
                        return absent
                question = (fixed.target_resource_type, target, fixed.target_id)
                condition = self.compiler.constant_target(question, inline=True)
                if not exclude:
                    condition = self._witness(question, condition)
                if exclude:
                    # Preflight proved the target depends only on actor shape.
                    # Its false arm removes nothing, even for a matching row.
                    if is_false(condition):
                        return _TRUE
                    assert is_true(condition) and filters and (at.row or at.key is not None)
                    # Negate the resolved WHERE condition. A bare Boolean
                    # function in Q adds a redundant "= True" bind on SQLite.
                    sizing = Query(model)
                    matches = Coalesce(Q(**filters), False, output_field=models.BooleanField())
                    local = WhereNode(negated=True)
                    local.add(
                        matches.resolve_expression(sizing, allow_joins=False), local.connector
                    )
                    condition = Q(local)
                elif filters:
                    condition = _and(Q(**filters), condition)
                elif not at.row and at.key is not None:
                    # A true witness is insufficient for a nullable link.
                    condition = _and(_not_null(at.ref), condition)
                if not exclude:
                    label = "kept:witness"

        if is_false(condition) or is_true(condition):
            return condition
        ref = F(f"_rebac_lookup_{len(self._lookups)}")
        if forward is not None:
            self._columns[ref] = forward
        if filters and sizing is None:
            # The surrounding condition may also contain markers. Resolve
            # just the filters here, including repeated JSON path parameters.
            try:
                filters_sql, filter_params = (
                    model._base_manager.using(self.compiler.using)
                    .filter(**filters)
                    .order_by()
                    .values("pk")
                    .query.get_compiler(using=self.compiler.using)
                    .as_sql()
                )
            except EmptyResultSet:
                return _FALSE
            self._joins[ref] = filters_sql.count(" JOIN ")
            # Replace the walk's scalar charge below with Django's actual cost.
            self._filter_cost[ref] = len(filter_params) - sum(
                value is not None and not key.endswith("__isnull") for key, value in filters.items()
            )
        if sizing is not None:
            # Count the complete local predicate in isolation. A JSON key can
            # bind its path several times, an IN can consume a scalar iterable,
            # and a Boolean column may have no RHS parameter at all.
            try:
                _, params = sizing.get_compiler(using=self.compiler.using).compile(
                    sizing.build_where(condition)
                )
            except FullResultSet:
                # An empty IN excludes nothing.
                return _TRUE
            self._local_binds[ref] = len(params)
        self._lookups[ref] = condition
        kind = f"{definition.resource_type}#{relation.name}" + (f"->{target}" if target else "")
        self._labels[ref] = ((kind, label),)
        if not at.row and (filters or isinstance(relation.backing, FieldBinding)):
            self._sources[ref] = at, model
        elif filters and not exclude:
            # A single-valued source filter can itself follow a relation.
            # Keep its joins off the selecting query.
            try:
                Query(model).build_where(Q(**filters))
            except FieldError:
                self._sources[ref] = at, model
        if (
            at.row
            and ref not in self._sources
            and (filters or (isinstance(relation.backing, FieldBinding) and forward is None))
        ):
            self._local_rows[ref] = model
        return Q(ref)

    def _generic(self, field: ResolvedFieldBacking, at: At, target: str | None) -> Q:
        """One declared type. Only the target's own rows can prove existence."""
        using = self.compiler.using
        model = field.source_model
        name = field.allowed.type
        column = field.type_column
        point = self.compiler.point
        decided = at.candidates and (
            self._typed
            or (
                point is not None
                and point.ref is at.ref
                and any(key == column.attname for key, _ in point.choices)
            )
        )
        label = "needed"
        if not decided:
            present = self._present.get(column)
            if present is None:
                label = "kept:declared"
            else:
                self.applied[column] = present
                if field.target_key not in present:
                    return _FALSE
        if target is None:
            # The compiler owns the canonical actor comparison, including
            # point choices, the natural key and the existence check.
            guard = child = self.compiler._field_relation(
                field, replace(at, row=True), Bound.LOWER, {}, None, False
            )
            if is_false(child):
                return _FALSE
        else:
            if point is not None and not point.may_name(field, at, using):
                return _FALSE
            identity = field.target_id_attr
            _, scalar = model_identity_fields(field.target_model, identity)
            child, delegated = self._child(
                at.resource_type, field, target, At(name, F(identity), scalar, True)
            )
            if delegated:
                label = "kept:delegated"
            if child is _BOUND:
                return self.compiler._bounded(at)
            if is_false(child):
                return _FALSE
            guard = Q(**field.filters) & field.generic_q(using, exists=False)

        # Size only the local predicate. The target projection itself has
        # no binds. Count its condition below it in the expanded walk.
        sizing = Query(model)
        try:
            _, params = sizing.get_compiler(using=using).compile(sizing.build_where(guard))
        except EmptyResultSet:
            return _FALSE
        ref = F(f"_rebac_lookup_{len(self._lookups)}")
        self._lookups[ref] = child
        self._generic_guards[ref] = guard
        self._local_binds[ref] = len(params)
        kind = f"{at.resource_type}#{field.relation.name}[{name}]"
        if target is not None:
            projection = field.target_model._base_manager.using(using).order_by().values("pk")
            self._paths[ref] = field, ((name, target),), projection
            kind += f"->{target}"
        self._labels[ref] = ((kind, label),)
        if not decided and column in self._present and self._present[column] is None:
            self._pending[ref] = column
        if at.row:
            self._local_rows[ref] = model
        else:
            self._sources[ref] = at, model
        return Q(ref)

    def _stored_group(self, definition: Definition, group: _StoredUnion, at: At) -> Q:
        outer = self._visits
        self._visits = self.compiler._follow(outer)
        result = self._stored(definition, group, at, None)
        self._visits = outer
        return result

    def _stored(
        self, definition: Definition, relation: Relation | _StoredUnion, at: At, target: str | None
    ) -> Q:
        shape = self._descriptions._stored_shape(
            definition, relation, at, Bound.LOWER, target, self._holds
        )
        if isinstance(shape, Q):
            return shape
        ref = F(f"_rebac_lookup_{len(self._lookups)}")
        self._lookups[ref] = shape
        if isinstance(relation, _StoredUnion):
            self._groups[ref] = relation
        profile = self._descriptions.profile
        labels = []
        for arm in relation.relations if isinstance(relation, _StoredUnion) else (relation,):
            key = definition.resource_type, arm.name
            unknown = target is None and (
                profile is None or (key not in profile and (PROFILE_ANY, arm.name) in profile)
            )
            if unknown and profile is not None:
                self.questions.add(key)
            kind = f"{key[0]}#{arm.name}" + (f"->{target}" if target else "")
            labels.append((kind, "kept:unknown" if unknown else "needed"))
        self._labels[ref] = tuple(labels)
        return Q(ref)

    def _expression(self, definition: Definition, expr: PermExpr, at: At) -> Q:
        if id(expr) in self.compiler._folded or isinstance(expr, PermNil):
            return _FALSE
        if isinstance(expr, PermRef):
            if is_builtin_reference(expr.name):
                shape = self.compiler.shape
                return _truth(
                    shape.authenticated if expr.name == "authenticated" else shape.anonymous
                )
            return self._holds((at.resource_type, expr.name), at)
        if isinstance(expr, PermArrow):
            return self._holds((at.resource_type, expr.via), at, expr.target)
        assert isinstance(expr, PermBinOp)
        if expr.op == "+":
            # Share the compiler's grouping after profile pruning. A grouped
            # lookup belongs to this union, never to any member's memo entry.
            selected, tagged = self.compiler._selected_union_arms(
                definition, expr, Bound.LOWER, self._visits
            )
            assert not tagged
            arms = self._descriptions._group_union_arms(
                definition, selected, Bound.LOWER, self._visits
            )
            parts = [
                self._stored_group(definition, arm, at)
                if isinstance(arm, _StoredUnion)
                else self._expression(definition, arm, at)
                for arm in arms
            ]
            return self._union(parts)
        left = self._expression(definition, expr.left, at)
        if expr.op == "-":
            if is_false(left):
                return left
            assert isinstance(expr.right, PermArrow)
            self._excluding += 1
            try:
                flag = self._holds(
                    (at.resource_type, expr.right.via), at, expr.right.target, exclude=True
                )
            finally:
                self._excluding -= 1
            return _and(left, flag)
        assert expr.op == "&"
        right = self._expression(definition, expr.right, at)
        return left if left is right else _and(left, right)

    def _union(self, parts: list[Q]) -> Q:
        result = _or(*{id(part): part for part in parts}.values())
        if result.connector != Q.OR:
            return result
        # Q flattens positive disjunctions, including a referenced
        # permission's union. Its immediate children are markers or
        # whole conjunctions. Never reach inside a guard or subtraction.
        children: dict[Any, None] = dict.fromkeys(result.children)
        # A direct alias can also name one member of a grouped lookup.
        grouped = {
            arm
            for child in children
            if isinstance(child, F) and child in self._groups
            for arm in self._labels[child]
        }
        pointers: dict[tuple[Any, ...], list[F]] = {}
        columns: dict[tuple[Any, ...], list[F]] = {}
        for child in tuple(children):
            if not isinstance(child, F):
                continue
            if len(self._labels[child]) == 1 and self._labels[child][0] in grouped:
                del children[child]
            elif child in self._columns and not self._joins.get(child):
                field, asked, remote = self._columns[child]
                # Distinct fixed choices may resolve to the very same live
                # check. Otherwise keep separate questions separate. Splitting
                # a compound target here can bury a formerly shared subquery.
                choice = (
                    self._terms[asked, remote, None, False]
                    if asked in self.compiler.witnessed
                    else asked
                )
                columns.setdefault(
                    (self._sources.get(child), field.source_model, remote, choice), []
                ).append(child)
            elif child in self._generic_guards and child in self._paths:
                field, _, _ = self._paths[child]
                filters = tuple((k, type(v), v) for k, v in sorted(field.filters.items()))
                pointer = field.generic, field.allowed.type, filters
                pointers.setdefault(pointer, []).append(child)

        for refs in columns.values():
            if len(refs) < 2:
                continue
            # The same column asks the same question with different
            # incoming filters. Keep it once, under their disjunction.
            first = refs[0]
            field, asked, remote = self._columns[first]
            target = self._terms[asked, remote, None, False]
            merged = F(f"_rebac_lookup_{len(self._lookups)}")
            guarded = all(self._columns[ref][0].filters for ref in refs)
            if guarded:
                guards = _or(*(Q(**self._columns[ref][0].filters) for ref in refs))
                target = guards & target
                self._filter_cost[merged] = sum(self._filter_cost.get(ref, 0) for ref in refs)
            self._lookups[merged] = target
            self._labels[merged] = tuple(arm for ref in refs for arm in self._labels[ref])
            if first in self._sources:
                self._sources[merged] = self._sources[first]
            elif guarded:
                self._local_rows[merged] = field.source_model
            for ref in refs:
                del children[ref]
            children[merged] = None

        for refs in pointers.values():
            if len(refs) < 2:
                continue
            # Factor the guard without changing any memoized alias. The
            # target's disjunction can itself contain repeated generic arms.
            first = refs[0]
            field, _, projection = self._paths[first]
            actions = tuple(sorted({k for ref in refs for k in self._paths[ref][1]}))
            condition = self._union([cast(Q, self._lookups[ref]) for ref in refs])
            merged = F(f"_rebac_lookup_{len(self._lookups)}")
            self._lookups[merged] = condition
            self._paths[merged] = field, actions, projection
            self._generic_guards[merged] = self._generic_guards[first]
            self._local_binds[merged] = self._local_binds[first]
            if first in self._sources:
                self._sources[merged] = self._sources[first]
            else:
                self._local_rows[merged] = self._local_rows[first]
            kind = " + ".join(self._labels[ref][0][0] for ref in refs)
            labels = tuple(dict.fromkeys(arm for ref in refs for arm in self._labels[ref]))
            self._labels[merged] = (
                labels
                if any(label == "kept:delegated" for _, label in labels)
                else ((kind, self._labels[first][0][1]),)
            )
            if first in self._pending:
                self._pending[merged] = self._pending[first]
            for ref in refs:
                del children[ref]
            children[merged] = None
        return Q(*children, _connector=Q.OR)

    @staticmethod
    def limits(using: str) -> _Size:
        connection = connections[using]
        structural = _KEY_LIMITS.get(connection.vendor, _UNMEASURED)
        limit = min(structural.binds, connection.features.max_query_params or structural.binds)
        height = compound_terms = maxsize
        if connection.vendor == "sqlite":
            connection.ensure_connection()
            raw = connection.connection
            height = raw.getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH)
            # SQLite's compound checker only enforces a positive limit.
            compound_terms = raw.getlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT) or maxsize
        copies = ctes.counts_cte_copies(connection)
        return structural._replace(
            binds=limit,
            named=limit,
            placed=limit if copies else maxsize,
            cursors=ctes._CURSOR_CEILING if copies else maxsize,
            nesting=maxsize,
            height=height,
            compound_terms=compound_terms,
        )

    def description(self) -> dict[str, Any]:
        delegated = {
            projected for ref, (projected, _) in self._delegated.items() if ref in self._uses
        }
        return self.size.description(
            distinct=len(self._uses) - len(self._shared),
            delegated_definitions=len(delegated),
            delegated_references=sum(self._uses[ref] for ref in self._delegated),
        )

    def _expression_height(
        self, model: type[models.Model], *, slots: int | None, fence: int
    ) -> tuple[int, int]:
        """Bound the fenced membership, before registering any of its lookups."""
        connection = connections[self.compiler.using]
        definitions: dict[str, ctes._Height] = {}
        operands: dict[F, WhereNode] = {}

        def height(expr: Any) -> ctes._Height:
            return ctes._Expansion.expression_height(expr, connection, definitions)

        def condition(q: Q, source: type[models.Model] | None = None) -> WhereNode:
            # Substitute measured operands, letting WhereNode.add squash
            # equal connectors exactly as Query._add_q does at resolution.
            result = WhereNode(connector=q.connector, negated=q.negated)
            for part in q.children:
                if isinstance(part, F):
                    child: Any = operands[part]
                elif isinstance(part, Q):
                    child = condition(part, source)
                elif isinstance(part, tuple):
                    name, value = part
                    if source is not None and (isinstance(value, models.QuerySet) or "__" in name):
                        # Resolve the lookup on the declaring model, so
                        # expression_height measures a subquery operand and
                        # transforms (notably JSON paths) by their types.
                        child = Query(source).build_filter(part)[0]
                    elif isinstance(value, models.QuerySet):
                        # Stored tuple fields compare subqueries only by IN.
                        assert name.endswith("__in"), name
                        h, peak, terms = height(value.query)
                        child = (h + 1, peak, terms)
                    else:
                        child = (3, 0, 0)  # qualified column and comparison
                else:
                    child = part
                result.add(child, q.connector)
            return result

        def membership(
            where: WhereNode,
            *,
            projection: int = 2,
            joins: int = 0,
            named: bool = False,
            lhs: int = 2,
            guarded: bool = False,
        ) -> ctes._Height:
            # A named set is reached through FROM in both placements. Its
            # body still resolves, but only the reference enters the IN.
            parsed, below, terms = height(where)
            resolved = max(parsed, 3) + joins if joins else parsed
            peak = max(projection, resolved + below)
            selected = 2 if named else max(projection, parsed)
            # _inline_match wraps the membership in CASE and IS NOT NULL.
            return max(lhs, selected) + 1 + 2 * guarded, peak, terms

        # The disposable compiler retains the Django trees in definition
        # order. Only costs reached from a surviving projection contribute.
        if self._sizing is not None and self._sizing.compiler is not None:
            for cte in self._sizing.compiler._id_set_names.values():
                definitions[cte.name] = height(cte.query)
            # As in emit(), delegated operands are ready before their
            # consumers, including a path moved ahead of its original arm.
            for ref, (projected, _) in self._delegated.items():
                if ref in self._uses:
                    projection = self._sizing.projections[projected]
                    assert not isinstance(projection, Q)
                    h, peak, terms = height(projection[2])
                    operands[ref] = WhereNode([(h + 1, peak, terms)])
        targets: dict[tuple[Key, ...], ctes._Height] = {}
        shared = set(self._shared.values())
        for ref in reversed(self._uses) if self._mixed else self._lookups:
            if ref not in self._uses or ref in operands:
                continue
            shape = self._lookups[ref]
            owner = self._shared.get(ref, ref)
            named = self._uses[ref] > 1 or ref in self._shared or ref in shared
            if ref in self._named_witnesses:
                _, peak, terms = height(self._named_witnesses[ref].query)
                # EXISTS, or a scalar SELECT tested for presence.
                operands[ref] = WhereNode([(3 + bool(self._columns), peak, terms)])
            elif isinstance(shape, _StoredShape):
                assert shape.last is not None
                query = shape.rows.query
                where = WhereNode(list(query.where.children))
                where.add(condition(shape.last), Q.AND)
                joins = sum(bool(table.join_type) for table in query.alias_map.values())
                native = shape.at.key is not None
                column = 2
                if native:
                    target = model_for_resource_type(shape.at.resource_type) or model
                    column = height(identity_codec(target).to_column("resource_id"))[0]
                    if owner in self._wire_sets:
                        # The wire body is named. A single native consumer
                        # still projects its conversion inline above it.
                        named = self._uses[ref] > 1
                # A matching delegated parent keeps the compiler's wire
                # guards, even when a positive reference elsewhere drops
                # them. Bound both null tests until the SQL signatures match.
                wire = not native and (
                    not named or owner in self._wire_sets or bool(self._delegated)
                )
                if wire:
                    where.add((3, 0, 0), Q.AND)
                lookup = membership(
                    where,
                    projection=column,
                    joins=joins,
                    named=named and not wire,
                    guarded=native and not named,
                )
                operands[ref] = WhereNode([(3, 0, 0), lookup] if wire else [lookup])
            else:
                source = (
                    self._sources[ref][1]
                    if ref in self._sources
                    else self._local_rows.get(ref, model)
                )
                convert = ref in self._sources and self._sources[ref][0].key is None
                lhs = height(identity_codec(source).to_column("subject_id"))[0] if convert else 2
                if ref in self._paths:
                    field, asked, target_rows = self._paths[ref]
                    if not asked:
                        h, peak, terms = height(target_rows.query)
                        operands[ref] = WhereNode([(max(lhs, h) + 1 + 2 * convert, peak, terms)])
                        continue
                    if ref in self._direct:
                        where = condition(shape, field.target_model)
                    else:
                        # The second path reads the first target. Its own
                        # discarded child markers need never have survived.
                        if asked not in targets:
                            targets[asked] = membership(
                                condition(shape, field.target_model),
                                named=self._target_uses[asked] > 1,
                            )
                        where = WhereNode([targets[asked]])
                    if field.generic is not None:
                        local = condition(self._generic_guards[ref], source)
                        local.add(where, Q.AND)
                        where = local
                    elif _joined_path(field):
                        local = condition(Q(**field.filters), source)
                        local.add(where, Q.AND)
                        where = local
                    else:
                        operands[ref] = where
                        continue
                else:
                    where = condition(shape, source)
                if ref in self._sources or (ref in self._local_rows and named):
                    where = WhereNode(
                        [
                            membership(
                                where,
                                joins=self._joins.get(ref, 0),
                                named=named,
                                lhs=lhs,
                                guarded=convert,
                            )
                        ]
                    )
                operands[ref] = where

        # pk AND revision, then one comparison per deadline. The fence
        # projects a literal with LIMIT 1 (height two) when selected by name.
        gate = 4 + len(self.compiler.fence)
        selected = gate if fence == 1 else 2
        if is_true(self.root):
            return selected + 2 + gate, 0
        root = WhereNode()
        if slots is not None:
            root.add((3, 0, 0), Q.AND)
        root.add((selected + 1, gate, 0), Q.AND)
        root.add(condition(self.root, model), Q.AND)
        h, peak, terms = membership(root)
        # Django tests the scope against True, or wraps it in candidate CASE.
        return h + 1 + peak, terms

    def too_large(
        self,
        model: type[models.Model],
        binds: int,
        limits: _Size,
        *,
        slots: int | None,
        complete: bool = False,
    ) -> bool:
        """Count each expanded occurrence, including a fixed target's live queries."""
        if is_false(self.root):
            return False
        connection = connections[self.compiler.using]
        # On copy-counting vendors the fence reads the table directly.
        fence = 1 + int(not ctes.counts_cte_copies(connection))
        if is_true(self.root):
            height, terms = self._expression_height(model, slots=slots, fence=fence)
            self.size = _Size(0, 0, binds, binds, binds, fence, 1, height, terms)
            return self.size.exceeds(limits)
        # A grouped lookup can hide a member needed separately under &
        # or -. Split only when that member survived union simplification.
        if self._groups:
            singles = {
                self._labels[child][0]
                for part in (self.root, *self._lookups.values())
                for clause in (part if isinstance(part, Q) else part.last,)
                if clause is not None
                for child in clause.flatten()
                if isinstance(child, F) and child in self._labels and len(self._labels[child]) == 1
            }
            for ref, group in self._groups.items():
                if singles.isdisjoint(self._labels[ref]):
                    continue
                grouped = self._lookups[ref]
                assert isinstance(grouped, _StoredShape)
                at = grouped.at
                self._lookups[ref] = _or(
                    *(
                        self._holds((at.resource_type, relation.name), at)
                        for relation in group.relations
                    )
                )
                self._labels[ref] = ()
                self._mixed = True

        # Count references to surviving definitions first. The source of a
        # path is independent of the incoming column or wire reference. A
        # named parent contains its children once, however often it is used.
        bodies = [self.root]
        projections: dict[tuple[tuple[str, str], ...], F] = {}
        while bodies:
            for ref in bodies.pop().flatten():
                if not isinstance(ref, F) or ref not in self._lookups:
                    continue
                lookup = self._lookups[ref]
                self._uses[ref] += 1
                if isinstance(lookup, _StoredShape) or (ref in self._sources and self._labels[ref]):
                    owner = projections.setdefault(self._labels[ref], ref)
                    if owner != ref:
                        if isinstance(lookup, _StoredShape):
                            first = self._lookups[owner]
                            assert isinstance(first, _StoredShape)
                            if first.at.key is not lookup.at.key:
                                self._wire_sets.add(owner)
                        self._shared[ref] = owner
                        continue
                if self._uses[ref] > 1 and (
                    isinstance(lookup, _StoredShape)
                    or ref in self._sources
                    or ref in self._local_rows
                ):
                    continue
                if ref in self._paths:
                    _, asked, _ = self._paths[ref]
                    if not asked:
                        continue
                    if ref not in self._direct:
                        self._target_uses[asked] += 1
                        if self._target_uses[asked] > 1:
                            continue
                if isinstance(lookup, Q):
                    if ref not in self._witnesses.values():
                        bodies.append(lookup)
                else:
                    assert lookup.last is not None
                    bodies.append(lookup.last)

        for ref in self._witnesses.values():
            if self._uses[ref] > 1:
                predicate = self._lookups[ref]
                assert isinstance(predicate, Q)
                self._named_witnesses[ref] = self.compiler._fixed_rows(predicate)

        # Charge a full expanded copy at every use, including references
        # to a named source or witness. Nothing has been registered yet.
        pending: list[tuple[Any, int]] = [(self.root, 0)]
        selects = deepest = joins = wrappers = 0
        references: list[tuple[str, int, int]] = []
        shared = set(self._shared.values())
        while pending:
            node, level = pending.pop()
            if isinstance(node, F):
                if node not in self._lookups:
                    continue
                if self._mixed:
                    # A shared FK target can be newer than its parent. The
                    # child's last visit is always after the parent's.
                    self._uses[node] = self._uses.pop(node)
                shape = self._lookups[node]
                joins += self._joins.get(node, 0)
                binds += self._filter_cost.get(node, 0)
                # An in-place name adds its own FROM to the body selected
                # through it. Count every occurrence, including shared paths.
                if (
                    node in self._shared
                    or node in shared
                    or (
                        self._uses[node] > 1
                        and (
                            node in self._sources
                            or node in self._local_rows
                            or isinstance(shape, _StoredShape)
                        )
                    )
                ):
                    wrappers += 1
                if node in self._delegated:
                    projected, _ = self._delegated[node]
                    assert self._sizing is not None
                    projection = self._sizing.projections[projected]
                    assert not isinstance(projection, Q)
                    references.append((projection[0], projection[1], level + 1))
                    selects += 1
                    level += 1
                elif node in self._named_witnesses:
                    selects += 1
                    binds += 1  # EXISTS projection over the named singleton.
                    pending.append((self._named_witnesses[node].query, level + 1))
                elif isinstance(shape, Q):
                    if node in self._sources:
                        selects += 1
                        level += 1
                        at, source = self._sources[node]
                        if self._delegated and node in self._paths and not self._paths[node][1]:
                            wrappers += 1
                        if at.key is None:
                            pending.append((identity_codec(source).to_column("subject_id"), level))
                    elif node in self._local_rows and self._uses[node] > 1:
                        selects += 1
                        level += 1
                    if node in self._local_binds:
                        binds += self._local_binds[node]
                        if node in self._generic_guards:
                            # Natural key and target rows are siblings, also
                            # for ALL and for an actor's exact comparison.
                            if node in self._direct:
                                selects += 1
                                deepest = max(deepest, level + 1)
                            else:
                                selects += 2
                                level += 1
                        if node in self._paths:
                            field, asked, _ = self._paths[node]
                            if asked:
                                if self._target_uses[asked] > 1:
                                    wrappers += 1
                                if _joined_path(field) and node not in self._direct:
                                    selects += 1
                                    level += 1
                                if not is_true(shape):
                                    pending.append((shape, level))
                    else:
                        pending.append((shape, level))
                else:
                    selects += 1
                    level += 1
                    if shape.at.key is not None:
                        # A key path can end in a different integer domain.
                        target = model_for_resource_type(shape.at.resource_type) or model
                        pending.append((identity_codec(target).to_column("resource_id"), level))
                        if self._shared.get(node, node) in self._wire_sets:
                            # Convert the shared wire projection at the native boundary.
                            selects += 1
                            level += 1
                    if self._uses[node] == 1 and (
                        self._delegated or (self._witnesses and shape.at.key is None)
                    ):
                        # The lookup can reuse a definition of a delegated set.
                        # Allow a reference as well as its full body.
                        wrappers += 1
                    # A wire projection may join both endpoint tables.
                    joins += sum(
                        bool(item.join_type) for item in shape.rows.query.alias_map.values()
                    )
                    pending.append((shape.rows.query.where, level))
                    assert shape.last is not None
                    pending.append((shape.last, level))
            elif isinstance(node, _PlannerBound):
                selects += 1
                level += 1
            elif isinstance(node, Query):
                # A fixed check shared with a target can refer to its
                # named projections instead of repeating their bodies.
                if self._delegated or self._witnesses:
                    wrappers += 1
                selects += 1
                level += 1
                joins += sum(bool(item.join_type) for item in node.alias_map.values())
                pending.append((node.where, level))
                pending.extend((expr, level) for expr in node.annotation_select.values())
                pending.extend((query, level) for query in node.combined_queries)
            elif isinstance(node, (Q, WhereNode)):
                pending.extend((child, level) for child in node.children)
            elif isinstance(node, tuple):
                name, value = node
                if not name.endswith("__isnull") and value is not None:
                    binds += len(value) if isinstance(value, (list, tuple)) else 1
            elif isinstance(node, _Conversion):
                # Inspect the codec's own guard, including repeated operands.
                original = node.get_source_expressions()[0]
                pending.append((node._expression(original, connection), level))
            elif isinstance(node, Lookup):
                pending.append((node.lhs, level))
                if not node.rhs_is_direct_value():
                    pending.append((node.rhs, level))
                elif not isinstance(node, IsNull):
                    binds += len(node.rhs) if isinstance(node, In) else 1
            elif isinstance(node, _Param) or (isinstance(node, Value) and node.value is not None):
                binds += 1
            elif hasattr(node, "get_source_expressions"):
                pending.extend((part, level) for part in node.get_source_expressions())
            if not complete and (
                selects > limits.selects or level > limits.depth or binds > limits.binds
            ):
                return True
            if level > deepest:
                deepest = level
        # The selecting row and its fence are outside the structural
        # budget. The lowered walk charges every copy of a named lookup.
        cursors = 1 + fence + selects + joins + wrappers - len(references)
        nesting = 1 + max(1, deepest)
        named = placed = binds
        height, terms = self._expression_height(model, slots=slots, fence=fence)
        if references:
            assert self._sizing is not None and self._sizing.compiler is not None
            measured = ctes.measure(
                tuple(self._sizing.compiler._id_sets.values()), references, connection
            )
            if measured is None:
                self.size = _Size(
                    selects,
                    deepest,
                    binds,
                    named,
                    placed,
                    cursors,
                    nesting + wrappers,
                    height,
                    terms,
                )
                return True
            named += measured.named
            placed += measured.binds
            cursors += measured.cursors
            nesting = max(nesting, measured.nesting)
        self.size = _Size(
            selects, deepest, binds, named, placed, cursors, nesting + wrappers, height, terms
        )
        return self.size.exceeds(limits)

    def emit(self) -> Q:
        """Children were described first. Register only repeated, surviving lookups."""
        emitted: dict[Any, Any] = {}
        delegated: dict[_TargetKey, models.QuerySet[Any]] = {}
        if self._delegated:
            # _existing_constant needs the actual fixed Q reached during
            # delegation. Frozen id sets cannot supply a predicate memo.
            self.compiler._fixed_probes = frozenset(
                (question[0], question[1])
                for question, ref in self._witnesses.items()
                if len(question) == 3 and ref in self._uses
            )
        for marker, (projected, column) in self._delegated.items():
            if marker not in self._uses:
                continue
            if projected not in delegated:
                answer = self._targets[projected].ids(self.compiler, projected[0])
                assert isinstance(answer, models.QuerySet)
                delegated[projected] = answer
            emitted[marker] = Q(**{f"{column}__in": delegated[projected]})
        # Fixed checks are described inline for sizing. When one reaches a
        # wire set also used by a surviving arm, let the reference compiler
        # name its nested sets now. Only _ids can establish an actual match
        # (including profile pruning and every bound operand).
        wire_keys = (
            {
                key
                for (key, at, target, _), part in self._terms.items()
                if at.key is None
                and target is None
                and any(isinstance(child, F) and child in self._uses for child in part.children)
            }
            if self._witnesses
            else set()
        )
        for question, ref in self._witnesses.items():
            if len(question) != 3 or ref not in self._uses:
                continue
            repeated = ref in self._named_witnesses
            if delegated:
                shared = self.compiler._existing_constant(question, repeated=repeated)
                if shared is not None:
                    emitted[ref] = shared
                    continue
            if wire_keys and not wire_keys.isdisjoint(
                self.compiler.program.reachable(question[:2])
            ):
                check = self.compiler.constant_target(question)
                if repeated:
                    self._named_witnesses[ref] = self.compiler._fixed_rows(check)
                else:
                    emitted[ref] = check
        joined: dict[F, Any] = {}
        targets: dict[tuple[Key, ...], models.QuerySet[Any]] = {}
        named: dict[F, models.QuerySet[Any]] = {}
        references = self._uses.copy()
        for ref, owner in self._shared.items():
            references[owner] += self._uses[ref]
        for ref in reversed(self._uses) if self._mixed else self._lookups:
            if ref not in self._uses or ref in emitted:
                continue
            if ref in self._named_witnesses:
                fixed_ids = self.compiler._ids(self._named_witnesses[ref])
                # A named fixed check has at most one row, projecting
                # either the non-null singleton key or EXISTS's literal.
                # Refer to that projection instead of binding it again.
                if self._columns:
                    emitted[ref] = Q(IsNull(models.Subquery(fixed_ids), False))
                else:
                    emitted[ref] = Q(Exists(fixed_ids))
                continue
            lookup = self._lookups[ref]
            owner = self._shared.get(ref, ref)
            uses = references[owner]
            if isinstance(lookup, Q):
                condition = cast(Q, lookup.replace_expressions(emitted)) if emitted else lookup
                using = self.compiler.using
                ids = named.get(owner)
                if ref in self._paths and ids is None:
                    field, asked, projection = self._paths[ref]
                    if ref in self._direct:
                        sets = [delegated[self._delegated[part][0]] for part in self._direct[ref]]
                        if field.generic is not None:
                            condition = self._generic_guards[ref] & _or(
                                *(Q(**field.target_in_filter(item)) for item in sets)
                            )
                        else:
                            (target_ids,) = sets
                            ids = (
                                field.queryset(using=using, target_ids=target_ids)
                                .order_by()
                                .values(field.source_id_attr)
                            )
                    elif asked:
                        if asked not in targets:
                            selected = (
                                projection if is_true(lookup) else projection.filter(condition)
                            )
                            targets[asked] = (
                                self.compiler._ids(selected)
                                if self._target_uses[asked] > 1
                                else selected
                            )
                        if field.generic is not None:
                            condition = self._generic_guards[ref] & Q(
                                **{f"{field.target_values_path()}__in": targets[asked]}
                            )
                        elif _joined_path(field):
                            # A chain of parent links can resolve entirely
                            # to the source column. Django already trimmed
                            # every join while sizing this exact path.
                            if (
                                self._sources[ref][0].row
                                and field.single_valued
                                and not self._joins[ref]
                            ):
                                emitted[ref] = Q(**field.filters) & Q(
                                    **field.target_in_filter(targets[asked])
                                )
                                continue
                            ids = (
                                field.queryset(using=using, target_ids=targets[asked])
                                .order_by()
                                .values(field.source_id_attr)
                            )
                        else:
                            emitted[ref] = Q(In(self._sources[ref][0].ref, targets[asked]))
                            continue
                    else:
                        ids = projection
                if ref in self._sources:
                    at, model = self._sources[ref]
                    if ids is None:
                        # Resolve even a primary-key parent link on its source
                        # row. A deferred FK can still name a missing source.
                        ids = (
                            model._base_manager.using(using)
                            .filter(condition)
                            .order_by()
                            .values(resource_id_attr(model))
                        )
                    if uses > 1 and owner not in named:
                        named[owner] = ids = self.compiler._ids(ids)
                    elif delegated and ref in self._paths and not self._paths[ref][1]:
                        # A joined actor lookup can also occur inside a target.
                        ids = self.compiler._ids(ids, existing_only=True)
                    # A positive native link is tested in WHERE. NULL can
                    # never select the source. A wire reference still needs
                    # the codec's guarded conversion.
                    condition = (
                        Q(In(at.ref, ids))
                        if at.key is not None
                        else self.compiler._inline_match(at, ids)
                    )
                elif ref in self._local_rows and uses > 1:
                    # The predicate belongs to this physical row, even when
                    # several rows share a resource identity.
                    ids = (
                        self._local_rows[ref]
                        ._base_manager.using(self.compiler.using)
                        .filter(condition)
                        .order_by()
                        .values("pk")
                    )
                    condition = Q(In(F("pk"), self.compiler._ids(ids)))
                emitted[ref] = condition
                continue
            assert lookup.last is not None
            # A cut can already own this tuple projection. Compare before
            # shortening its native alias, joining a set or dropping the
            # wire null checks. The latter are part of the *parent's* SQL
            # signature. Keep the shorter references on a miss.
            fixed_set = bool(wire_keys) and lookup.at.key is None and uses == 1
            if (delegated or fixed_set) and owner not in self._wire_sets:
                replacements = emitted
                for part in lookup.last.flatten():
                    if not isinstance(part, F) or part not in named:
                        continue
                    nested = self._lookups[part]
                    if isinstance(nested, _StoredShape) and nested.at.key is None:
                        membership = self.compiler._membership(
                            nested.at.ref, named[part], materialized=False, converted=False
                        )
                        replacements = {**replacements, part: membership}
                last = cast(Q, lookup.last.replace_expressions(replacements))
                rows, converted = self.compiler._tuple_identity_rows(lookup.at, lookup.rows, last)
                ids = self.compiler._ids(
                    rows, materialized=lookup.at.candidates and converted, existing_only=True
                )
                if ids is not rows:
                    named[ref] = ids
                    if fixed_set:
                        joined[ref] = next(
                            cte
                            for cte in self.compiler._id_set_names.values()
                            if cte.name == ids.query.base_table
                        )
                    emitted[ref] = Q(In(lookup.at.ref, ids))
                    continue
            if emitted:
                last = lookup.last
                replacements = emitted
                if joined:
                    for part in last.flatten():
                        if not isinstance(part, F) or part not in joined:
                            continue
                        # One of the two consumers can join the shared set
                        # inside the tuple projection. Keep direct subjects
                        # on a miss. Multiplicity cannot escape the outer IN.
                        cte = joined[part]
                        column = cte.col.resource_id
                        rows = cte.join(lookup.rows, subject_id=column, _join_type=LOUTER)
                        lookup = replace(lookup, rows=rows)
                        replacements = {**replacements, part: Q(IsNull(column, False))}
                lookup = replace(lookup, last=cast(Q, last.replace_expressions(replacements)))
            if owner in self._wire_sets:
                # Keep one wire lookup for every incoming domain. Only
                # native consumers need the compiler's guarded conversion.
                if owner not in named:
                    wire, _ = self.compiler._tuple_identity_rows(
                        replace(lookup.at, key=None), lookup.rows, lookup.last
                    )
                    named[owner] = self.compiler._ids(wire)
                if lookup.at.key is None:
                    emitted[ref] = self.compiler._membership(
                        lookup.at.ref, named[owner], materialized=False, converted=False
                    )
                    continue
                lookup = replace(lookup, rows=named[owner], last=None)
                uses = self._uses[ref]
            emitted[ref] = (
                self.compiler._named_membership(lookup, inline_guard=True)
                if uses > 1
                else self.compiler._inline_membership(
                    lookup, reuse=bool(delegated) and owner in self._wire_sets
                )
            )
        return cast(Q, self.root.replace_expressions(emitted)) if emitted else self.root


@dataclass(frozen=True)
class _At:
    """The object a condition is about, as the query being filtered reads it.

    ``model`` when the object is that query's own row. Otherwise ``ref`` is its
    wire id: a column of the query (a relationship row's subject) or a value.
    """

    model: type[models.Model] | None
    ref: Any


class _Rows:
    def __init__(self, walk: walking._Walk, *, limit: int | None = _SUBQUERIES) -> None:
        self.walk = walk
        self.limit = limit
        self.schema = walk.schema
        self.program = walk.program
        self.actor = walk.actor
        self.using = walk.using
        self._memo: dict[tuple[Any, ...], Q | None] = {}
        # Why the permission keeps the compiled scope, where it does (``explain``).
        self.blocked: list[str] = []
        # The subqueries each condition built here is written with, by identity.
        self._sizes: dict[int, tuple[Q, int]] = {}

    # ---------- Size: a condition is written out wherever it is used ----------

    def _no(self, reason: str) -> Q | None:
        """This part cannot be written as a row condition: remember why, and say so."""
        if reason not in self.blocked:
            self.blocked.append(reason)
        return None

    def _size(self, condition: Q) -> int:
        return self._sizes.get(id(condition), (condition, 0))[1]

    def _sized(self, condition: Q, size: int) -> Q:
        if self.limit is not None and size > self.limit:
            raise _TooLarge
        self._sizes[id(condition)] = (condition, size)
        return condition

    def _exists(self, rows: Any, *inside: Q) -> Q:
        """``EXISTS(rows)``, counted with the conditions its rows were filtered by."""
        return self._sized(Q(Exists(rows)), 1 + sum(self._size(part) for part in inside))

    def _any(self, *parts: Q) -> Q:
        distinct = list({id(part): part for part in parts}.values())
        found = _or(*distinct)
        if any(found is part for part in distinct) or is_true(found) or is_false(found):
            return found
        return self._sized(found, sum(self._size(part) for part in distinct))

    def _all(self, *parts: Q) -> Q:
        distinct = list({id(part): part for part in parts}.values())
        found = _and(*distinct)
        if any(found is part for part in distinct) or is_true(found) or is_false(found):
            return found
        return self._sized(found, sum(self._size(part) for part in distinct))

    # ---------- The permission ----------

    def holds(self, key: Key, at: _At, path: frozenset[Key]) -> Q | None:
        """The condition under which the actor holds ``key`` on the object at ``at``."""
        if key not in self.program.dependencies:
            return _FALSE
        if key in path or self.walk.handed_over(key):
            kind = (
                "a recursion" if key in self.program.recursive else "a caveated relation or a cycle"
            )
            return self._no(f"{key[0]}#{key[1]}: {kind}")
        memo = (key, at.model, _ref_key(at.ref))
        if memo in self._memo:
            return self._memo[memo]
        found = self._memo[memo] = self._node(key, at, path | {key})
        return found

    def _node(self, key: Key, at: _At, path: frozenset[Key]) -> Q | None:
        definition = self.schema.get_definition(key[0])
        if definition is None:
            return _FALSE
        relation = next((r for r in definition.relations if r.name == key[1]), None)
        if relation is not None:
            return self._through(definition, relation, None, at, path)
        permission = self.schema.get_permission(*key)
        if permission is None:
            return _FALSE
        return self._expression(definition, permission.expression, at, path)

    def _expression(
        self, definition: Definition, expr: PermExpr, at: _At, path: frozenset[Key]
    ) -> Q | None:
        if isinstance(expr, PermNil):
            return _FALSE
        if isinstance(expr, PermRef):
            # The walk's actor is a plain subject with an id: authenticated, not anonymous.
            if expr.name == "authenticated":
                return _TRUE
            if expr.name == "anonymous":
                return _FALSE
            return self.holds((definition.resource_type, expr.name), at, path)
        if isinstance(expr, PermArrow):
            relation = next((r for r in definition.relations if r.name == expr.via), None)
            if relation is None:
                return _FALSE
            return self._through(definition, relation, expr.target, at, path)
        if not isinstance(expr, PermBinOp) or expr.op not in ("+", "&", "-"):
            return None
        left = self._expression(definition, expr.left, at, path)
        right = self._expression(definition, expr.right, at, path)
        if left is None or right is None:
            return None
        if expr.op == "+":
            return self._any(left, right)
        if expr.op == "&":
            return self._all(left, right)
        return self._all(left, self._excluded(right, at))

    def _excluded(self, condition: Q, at: _At) -> Q:
        """``NOT condition``, two-valued: a condition that is unknown on a row excludes nothing.

        A column condition on the row can be NULL, so it is asked of the row
        again through ``NOT EXISTS``. Away from a row every condition is an
        ``EXISTS`` or a constant, and ``NOT`` is exact.
        """
        if at.model is None or is_true(condition) or is_false(condition):
            negated = _not(condition)
            if not (is_true(negated) or is_false(negated)):
                self._sized(negated, self._size(condition))
            return negated
        identity = walking._integer_identity(at.model)
        assert identity is not None
        again = (
            at.model._base_manager.using(self.using)
            .filter(**{identity.attname: OuterRef(identity.attname)})
            .filter(condition)
        )
        return self._sized(~Q(Exists(again)), 1 + self._size(condition))

    def _through(
        self,
        definition: Definition,
        relation: Relation,
        target: str | None,
        at: _At,
        path: frozenset[Key],
    ) -> Q | None:
        if isinstance(relation.backing, FieldBinding):
            return self._field(definition, relation, target, at, path)
        if isinstance(relation.backing, ConstBinding):
            return self._constant(definition, relation, target, at, path)
        if relation.backing is not None:
            kind = "a lineage" if isinstance(relation.backing, LineageBinding) else "an attribute"
            return self._no(f"{definition.resource_type}#{relation.name}: {kind} backing")
        return self._stored(definition, relation, target, at, path)

    def _below(self, at: _At) -> Any:
        """The object's wire id, as a subquery of the query being filtered reads it."""
        if at.model is None:
            return _one_level_out(at.ref)
        identity = walking._integer_identity(at.model)
        assert identity is not None
        # An integer key written as text is its canonical wire id: no guard is needed.
        return Cast(OuterRef(identity.attname), models.TextField())

    def _stored(
        self,
        definition: Definition,
        relation: Relation,
        target: str | None,
        at: _At,
        path: frozenset[Key],
    ) -> Q | None:
        if relation.with_expiration:
            # The compiled scope binds one instant per statement.
            return self._no(f"{definition.resource_type}#{relation.name}: an expiring relation")
        shapes = self.walk.stored_shapes(relation, target)
        if shapes is None:
            return self._no(f"{definition.resource_type}#{relation.name}: its subject shape")
        named, through = shapes
        parts: list[Q] = []
        if named:
            parts.append(
                Q(subject_type=self.actor.subject_type, subject_relation="")
                & Q(subject_id__in=sorted(named))
            )
        for subject_type, subject_relation in sorted(through):
            name = target if target is not None else subject_relation
            inner = self.holds((subject_type, name), _At(None, F("subject_id")), path)
            if inner is None:
                return None
            if is_false(inner):
                continue
            shape = Q(subject_type=subject_type, subject_relation=subject_relation) & ~Q(
                subject_id="*"
            )
            if is_true(inner):
                parts.append(shape)
            else:
                parts.append(self._sized(shape & inner, self._size(inner)))
        if not parts:
            return _FALSE
        live = Q(expires_at__isnull=True)
        tuples: Any = walking._relationships().objects.using(self.using)
        rows = (
            tuples.wire_projection()
            .filter(
                resource_type=definition.resource_type,
                relation=relation.name,
                caveat_name="",
            )
            .filter(live)
            .filter(resource_id=self._below(at))
            .filter(_or(*parts))
        )
        return self._exists(rows, *parts)

    def _field(
        self,
        definition: Definition,
        relation: Relation,
        target: str | None,
        at: _At,
        path: frozenset[Key],
    ) -> Q | None:
        backed = self.walk._backed(definition, relation)
        if backed is None:
            cause = (
                walking.backing_obstacle(definition, relation) or "a backing the walk does not read"
            )
            return self._no(f"{definition.resource_type}#{relation.name}: {cause}")
        resolved, source = backed
        [allowed] = relation.allowed_subjects
        if allowed.wildcard or allowed.id or allowed.with_caveat:
            return self._no(f"{definition.resource_type}#{relation.name}: its subject shape")
        if allowed.relation and not self.walk._is_relation(allowed.type, allowed.relation):
            return _FALSE
        column = cast(models.ForeignKey[Any, Any], resolved.field).attname
        parent = walking._integer_identity(resolved.target_model)
        assert parent is not None
        name = target if target is not None else (allowed.relation or None)
        present = Q(**{f"{column}__isnull": False})
        if name is None:
            codec = identity_codec(resolved.target_model, resolved.target_id_attr)
            if allowed.type != self.actor.subject_type or not codec.is_canonical(
                self.actor.subject_id, using=self.using
            ):
                return _FALSE
            own = present & Q(**{column: parent.to_python(self.actor.subject_id)})
        else:
            inner = self.holds((allowed.type, name), _At(resolved.target_model, None), path)
            if inner is None:
                return None
            if is_false(inner):
                return _FALSE
            if is_true(inner):
                own = present
            else:
                parents = (
                    resolved.target_model._base_manager.using(self.using)
                    .filter(**{parent.attname: OuterRef(column)})
                    .filter(inner)
                )
                own = self._exists(parents, inner)
        # Only the rows the backing's source-column filters select carry the edge.
        if resolved.filters:
            selected = self._selected(resolved.source_model, resolved.filters)
            own = self._sized(selected & own, self._size(selected) + self._size(own))
        if at.model is not None:
            return own if at.model is resolved.source_model else None
        # The object is named by its wire id: the condition holds on its row, if it has one.
        codec = identity_codec(resolved.source_model, resource_id_attr(resolved.source_model))
        rows = (
            resolved.source_model._base_manager.using(self.using)
            .filter(**{source.attname: codec.to_column(self._below(at))})
            .filter(own)
        )
        return self._exists(rows, own)

    def _selected(self, model: type[models.Model], filters: dict[str, Any]) -> Q:
        """A backing's source filters as a condition on the row of ``model``.

        A scope is added to a query that admits no join. Filters on the row's
        own columns are written in place; filters that follow a relation ask
        the row again in a subquery, where they may join.
        """
        selected = Q(**filters)
        try:
            Query(model).build_where(selected)
        except FieldError:
            identity = walking._integer_identity(model)
            assert identity is not None
            again = (
                model._base_manager.using(self.using)
                .filter(**{identity.attname: OuterRef(identity.attname)})
                .filter(selected)
            )
            return self._exists(again)
        return selected

    def _constant(
        self,
        definition: Definition,
        relation: Relation,
        target: str | None,
        at: _At,
        path: frozenset[Key],
    ) -> Q | None:
        """A fixed object: the same answer for every row its filters select."""
        resolved = resolve_const_backing(definition, relation)
        if resolved is None or len(relation.allowed_subjects) != 1:
            return None
        [allowed] = relation.allowed_subjects
        if allowed.wildcard or allowed.id or allowed.with_caveat:
            return None
        if allowed.relation and not self.walk._is_relation(allowed.type, allowed.relation):
            return _FALSE
        name = target if target is not None else (allowed.relation or None)
        if name is None:
            reached: Q | None = _truth(
                allowed.type == self.actor.subject_type
                and resolved.target_id == self.actor.subject_id
            )
        else:
            fixed = Value(resolved.target_id, output_field=models.TextField())
            reached = self.holds((allowed.type, name), _At(None, fixed), path)
        filters = resolved.filters
        if reached is None or is_false(reached) or not filters:
            return reached
        selected = self._selected(resolved.source_model, filters)
        if at.model is not None:
            return self._all(selected, reached) if at.model is resolved.source_model else None
        source = walking._integer_identity(resolved.source_model)
        if source is None:
            return None
        codec = identity_codec(resolved.source_model, resource_id_attr(resolved.source_model))
        rows = (
            resolved.source_model._base_manager.using(self.using)
            .filter(**{source.attname: codec.to_column(self._below(at))})
            .filter(selected)
        )
        return self._all(self._exists(rows), reached)


def _ref_key(ref: Any) -> Any:
    if ref is None:
        return None
    if isinstance(ref, Value):
        return ("value", ref.value)
    return ("column", getattr(ref, "name", repr(ref)))
