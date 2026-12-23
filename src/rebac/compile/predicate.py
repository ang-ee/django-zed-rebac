"""Compile schema permission membership into Django ORM predicates.

No application resource IDs are read into Python.  A predicate evaluates at
an identity expression, so a tuple-only object can participate in both grants
and exclusions without a corresponding model row.

Three rules shape every statement:

* a disjunction over a row is one semi-join against a union of id sets, never
  ``OR`` over subqueries, and a negated disjunction is a conjunction of ``NOT
  EXISTS``;
* an arm over a multi-valued path is its own subquery, so two arms never share
  a join;
* an uncorrelated id set is one CTE of its statement (``Compiler._ids``),
  defined once however many arms reach it and selected by name, so building a
  statement does not re-resolve its subqueries at every level; the statement's
  outermost SQL compiler emits the sets registered by ``Compiler.statement``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from django.db.models import Exists, Expression, F, OuterRef, Q, QuerySet, Value
from django.db.models.expressions import BaseExpression, Col
from django.db.models.fields.related_lookups import RelatedExact, RelatedIn
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact, In, IntegerFieldExact, IsNull, LessThan
from django_cte import CTE, with_cte

from .._id import integer_primary_key, model_identity_fields, resource_id_attr
from ..actors import is_anonymous_actor
from ..codec import identity_codec
from ..composition import TaggedComposition
from ..conf import app_settings
from ..errors import SchemaError
from ..field_backing import (
    ResolvedAttributeBacking,
    ResolvedConstBacking,
    ResolvedFieldBacking,
    ResolvedLineageBacking,
    _content_type,
    _relation_path,
    _resolve_field_backing,
    resolve_attribute_backing,
    resolve_const_backing,
    resolve_field_backing,
    resolve_lineage_backing,
)
from ..resources import model_for_resource_type, model_for_subject_type
from ..schema.ast import (
    AllowedSubject,
    AttributeBinding,
    ConstBinding,
    Definition,
    FieldBinding,
    LineageBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    PermNil,
    PermRef,
    Relation,
    Schema,
    is_builtin_reference,
    member,
)
from ..types import SubjectRef
from . import ctes
from .ctes import ActorNative, Marker, id_name, safe_name, signature, statement_now, table_names
from .program import CompileProgram, Key

if TYPE_CHECKING:
    from .read import _Operation

# Markers kept beside the visit counts of a path through the policy.
_HOPS: Key = ("#hops", "")
type _Dependencies = dict[str, ctes.Definition]


class Bound(StrEnum):
    LOWER = "lower"
    UPPER = "upper"

    def opposite(self) -> Bound:
        return Bound.UPPER if self is Bound.LOWER else Bound.LOWER


@dataclass(frozen=True, slots=True)
class At:
    """Object identity in the query currently receiving the compiled Q.

    ``key`` is the scalar field whose value ``ref`` carries.  It can differ
    from this resource type's REBAC identity (a foreign key with ``to_field``).
    ``None`` means a canonical wire ID in a tuple or literal.
    Only the statement's model candidates request a conversion fence;
    row-shaped arrow targets are not candidates of that statement.
    """

    resource_type: str
    ref: Expression | F | OuterRef
    key: models.Field[Any, Any] | None
    row: bool
    candidates: bool = False
    # A unique model row bounded by the selecting statement, on PostgreSQL.
    restricted: bool = False
    # The statement's identity slots: the only values this row's identity can
    # take. A union of the row's ids keeps only them.
    slots: tuple[Any, ...] = ()


class CaveatVerdicts(Protocol):
    def condition_q(self, prefix: str, bound: Bound) -> Q: ...


@dataclass(frozen=True, slots=True)
class _StoredUnion:
    """One union's SQL operand, never a logical relation or memo key."""

    relations: tuple[Relation, ...]
    allowed_subjects: tuple[AllowedSubject, ...]
    with_expiration: bool


@dataclass(frozen=True, slots=True)
class _StoredShape:
    """Live relationship rows at an identity, with subject admission applied last."""

    at: At
    rows: QuerySet[Any]
    last: Q | None


# ---------- Constants and two-valued connectives ----------

_TRUE: Final = Q(Value(True, output_field=models.BooleanField()))
_FALSE: Final = Q(Value(False, output_field=models.BooleanField()))


def _truth(value: bool) -> Q:
    return _TRUE if value else _FALSE


def is_true(q: Q) -> bool:
    return q is _TRUE


def is_false(q: Q) -> bool:
    return q is _FALSE


def _or(*parts: Q) -> Q:
    kept = _one_bound([part for part in parts if part is not _FALSE])
    if any(part is _TRUE for part in kept):
        return _TRUE
    if not kept:
        return _FALSE
    result = kept[0]
    for part in kept[1:]:
        result = result | part
    return result


def _and(*parts: Q) -> Q:
    kept = [part for part in parts if part is not _TRUE]
    if any(part is _FALSE for part in kept):
        return _FALSE
    if any(part is _BOUND for part in kept):
        # Never holds, whatever stands beside it; the planning size stays.
        return _BOUND
    if not kept:
        return _TRUE
    result = kept[0]
    for part in kept[1:]:
        result = result & part
    return result


def _not(q: Q) -> Q:
    if q is _TRUE:
        return _FALSE
    if q is _FALSE or q is _BOUND:
        return _TRUE
    return ~q


def _one_bound(parts: list[Q]) -> list[Q]:
    """``parts`` with one planner's bound at most: a second sizes nothing the first does not."""
    if sum(part is _BOUND for part in parts) < 2:
        return parts
    first = parts.index(_BOUND)
    return [part for index, part in enumerate(parts) if part is not _BOUND or index == first]


def _one_level_out(ref: Any) -> Any:
    """``ref`` as a subquery one level deeper sees it.

    A column of the enclosing query becomes an ``OuterRef``, and an
    ``OuterRef`` already reaching out reaches one level further
    (``OuterRef(OuterRef(...))``): an exclusion inside an exclusion nests one
    subquery inside another.  References inside an expression are moved the
    same way; a value is left as it is.
    """
    if isinstance(ref, OuterRef):
        return OuterRef(ref)
    if isinstance(ref, F):
        return OuterRef(vars(ref)["name"])
    sources = getattr(ref, "get_source_expressions", None)
    parts: list[Any] = list(cast(Iterable[Any], sources())) if callable(sources) else []
    if not parts:
        return ref
    moved = ref.copy()
    moved.set_source_expressions([None if part is None else _one_level_out(part) for part in parts])
    return moved


# Scope choices use natural keys, not connection-local ContentType ids.
TypeChoices = tuple[tuple[str, tuple[tuple[str, str], ...]], ...]


@dataclass(frozen=True)
class PointRow:
    """Content-type choices at one row reference, never a traversed row.

    ``ref`` is the statement's reference to the row; ``types`` maps each
    content-type column's attname to its value for an exact point check.
    ``choices`` are proved by a scope's WHERE or read from its candidates.
    Omitting positive arms outside those choices remains a lower bound even
    if a candidate changes between preparation and the scope statement.
    """

    ref: Any
    types: tuple[tuple[str, Any], ...]
    # A scope's union of target choices needs no point-value witness.
    choices: TypeChoices = ()

    def may_name(self, resolved: ResolvedFieldBacking, at: At, using: str) -> bool:
        if resolved.generic is None or at.ref is not self.ref:
            return True
        column = resolved.source_model._meta.get_field(resolved.generic.ct_field)
        name = cast(Any, column).attname
        for constrained, targets in self.choices:
            if constrained == name:
                return (
                    resolved.target_model._meta.app_label,
                    resolved.target_model._meta.model_name,
                ) in targets
        stored = dict(self.types).get(name, _ABSENT)
        if stored is _ABSENT:
            return True
        content_type = _content_type(resolved.target_model, using)
        return content_type is not None and content_type.pk == stored


_ABSENT: Any = object()


def _not_null(expr: Expression | F | OuterRef) -> Q:
    """Whether an object reference is not NULL; true, unsent, for a placeholder that never is.

    A column, a conversion of a wire id, or a parameter in general can be NULL. A
    placeholder declared ``never_null`` (a point check's resource id, bound to an
    ``ObjectRef``'s id, which is never ``None``) cannot. Django decides the test of a
    ``Value`` itself, but not of a parameter it cannot see into, and ``%s IS NOT NULL``
    gives PostgreSQL no type for that parameter when parameters are bound on the server.
    """
    if isinstance(expr, _Param) and expr.never_null:
        return _TRUE
    return Q(IsNull(expr, False))


def _before(now: Expression, deadline: datetime) -> Q:
    return Q(LessThan(now, Value(deadline, output_field=models.DateTimeField())))


def _one_object(ref: Any) -> bool:
    """The reference is a statement constant: a value or a bound parameter."""
    return isinstance(ref, (Value, _Param))


# ---------- The actor ----------


ACTOR_WIRE: Final = Marker("actor wire id")
# In an actor's grant profile, the resource type of an entry that names a
# relation on every type: ``(PROFILE_ANY, "reader")`` (``read._actor_profile``).
# No resource type is spelled this way.
PROFILE_ANY: Final = "*"
CLOCK: Final = Marker("clock")


class _Param(Expression):
    """One statement parameter whose value is bound when the statement runs.

    ``never_null`` declares that the value bound is never NULL (``_not_null``).
    """

    def __init__(
        self, marker: object, output_field: models.Field[Any, Any], *, never_null: bool = False
    ) -> None:
        super().__init__(output_field=output_field)
        self.marker = marker
        self.never_null = never_null

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        return "%s", (self.marker,)


class _PlannerBound(Expression):
    """A condition that never holds and that PostgreSQL cannot fold: an id set's planning size.

    It stands where an actor's profile folded a constant arm (proposal 0019).
    PostgreSQL plans a scalar subquery as a parameter it does not know, so the
    arm keeps the size of its table in the estimate, and runs nothing: the
    false parameter gates the scan. PostgreSQL has no other way to be told
    that a set may be large.
    """

    def __init__(self) -> None:
        # A Boolean output makes it a condition a filter accepts.
        super().__init__(output_field=models.BooleanField())

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        return "(SELECT FALSE)", ()


# The one condition that stands for a folded constant arm. It is false like
# ``_FALSE`` and is kept where ``_FALSE`` is dropped, once per disjunction: a
# union of bounds is one bound, a bound beside or less anything is that bound,
# so a permission made of folded arms alone builds no id set of its own.
_BOUND: Final = Q(_PlannerBound())


def clock() -> Expression:
    """The statement's instant, as one parameter bound when the statement runs."""
    return _Param(CLOCK, models.DateTimeField())


def bind(params: Iterable[Any], actor: SubjectRef, connection: Any) -> list[Any]:
    """Replace the actor and clock placeholders of a parametric statement.

    Every occurrence of the clock in one statement gets the same instant: a
    fact that appears under both polarities must not be read at two times.
    """
    bound: list[Any] = []
    now: Any = None
    for param in params:
        if param is ACTOR_WIRE:
            bound.append(actor.subject_id)
        elif param is CLOCK:
            if now is None:
                now = models.DateTimeField().get_db_prep_value(statement_now(), connection, False)
            bound.append(now)
        elif isinstance(param, ActorNative):
            field = param.field
            bound.append(
                field.get_db_prep_value(field.to_python(actor.subject_id), connection, False)
            )
        else:
            bound.append(param)
    return bound


@dataclass(frozen=True, slots=True)
class ActorShape:
    """Everything about the actor that can change the shape of a statement.

    The id itself is a parameter.  ``named_id`` is the id only when the schema
    names it (an allowed subject with an id, a constant target); ``canonical``
    says whether the id is a valid identity of the actor type's own model.
    """

    type: str
    relation: str
    canonical: bool
    named_id: str | None
    authenticated: bool
    anonymous: bool
    # The model used to establish canonicality, not another statement key.
    identity: tuple[Any, str] | None = field(compare=False, repr=False)


def actor_shape(program: CompileProgram, actor: SubjectRef, using: str) -> ActorShape:
    target = model_for_subject_type(actor.subject_type)
    canonical = False
    if target is not None:
        try:
            canonical = identity_codec(target[0], target[1]).is_canonical(
                actor.subject_id, using=using
            )
        except SchemaError:
            canonical = False
    anonymous = is_anonymous_actor(actor)
    return ActorShape(
        actor.subject_type,
        actor.optional_relation,
        canonical,
        actor.subject_id if actor.subject_id in program.named_ids(actor.subject_type) else None,
        not anonymous and actor.subject_id != "",
        anonymous,
        target,
    )


def _fixed(relation: Relation | None) -> bool:
    """Whether a relation names one fixed object, whatever the row: a constant without filters.

    An arm through it holds on every object of its type or on none.
    """
    return (
        relation is not None
        and isinstance(relation.backing, ConstBinding)
        and not relation.backing.filters
    )


@dataclass(frozen=True, slots=True)
class ActorOperands:
    """Native and wire projections of a checked correlated subject identity."""

    native: BaseExpression
    wire: BaseExpression


class Compiler:
    """One predicate compiler for scopes and point membership.

    The caller supplies the same effective schema for every bound of an
    operation.  Caveat verdicts are prepared by the read operation, then
    injected here; the SQL still witnesses each matching tuple at execution.

    ``parametric`` compiles the actor's id as a placeholder (see ``bind``), so
    the statement depends only on the actor's shape and can be kept.

    ``fold`` names a permission whose constant arms (``constant_arms``) are
    known not to hold for the actor: the lower bound compiles them as false.
    ``witnessed`` names inherited targets whose positive constant-arm answers
    select their live recheck alone at the lower bound. Stale answers can deny
    other grants until the next evaluator scope, but never admit extra rows.
    ``covered`` names targets the actor's witnesses cover in the evaluator
    scope rendering this compiler (``CONS.covered-read-scope``): in positive
    position at the lower bound a field arm to one is its link's existence
    test. Every other route to the target stays exact.
    """

    def __init__(
        self,
        schema: Schema,
        actor: SubjectRef,
        using: str,
        *,
        tagged: TaggedComposition | None = None,
        verdicts: CaveatVerdicts | None = None,
        now: Expression | None = None,
        depth_limit: int | None = None,
        program: CompileProgram | None = None,
        operation: _Operation | None = None,
        parametric: bool = False,
        point: PointRow | None = None,
        fold: Key | None = None,
        witnessed: frozenset[Key] = frozenset(),
        covered: frozenset[Key] = frozenset(),
        answers: Mapping[tuple[str, str, str], bool] | None = None,
        profile: frozenset[Key] | None = None,
        arm_memo: dict[Key, tuple[PermExpr, ...]] | None = None,
        true_unions: dict[int, bool] | None = None,
        fence: tuple[tuple[datetime, bool], ...] = (),
        actor_identity: ActorOperands | None = None,
        even_exclusion_facts: bool = False,
        subject_set_constraints: bool = True,
        constraint: bool = False,
    ) -> None:
        self.schema = tagged.schema if tagged is not None else schema
        self.actor = actor
        self.using = using
        self.tagged = tagged
        self.verdicts = verdicts
        # The application clock, never the database's.  A parametric
        # statement binds it when its outermost SELECT compiles; any other
        # reads it now, while building the predicate.
        self.now = (
            now
            if now is not None
            else clock()
            if parametric
            else Value(statement_now(), output_field=models.DateTimeField())
        )
        self.depth_limit = app_settings.REBAC_DEPTH_LIMIT if depth_limit is None else depth_limit
        self.program = program if program is not None else CompileProgram.build(self.schema)
        self.parametric = parametric
        self.point = point
        self.witnessed = witnessed
        self.covered = covered
        # Fixed-target answers pinned and keyed by the scope owner. No folds
        # an arrow; a qualifying yes selects its live union arm (proposal 0026).
        self.answers = answers if answers is not None else {}
        self.fence = fence
        # A union's ordinary TRUE proof reads neither profile nor answers.
        # Caveat verdicts restrict it to this compiler, as for constant arms.
        self._true_unions: dict[int, bool] = (
            true_unions
            if true_unions is not None
            and verdicts is not None
            and getattr(verdicts, "empty", False)
            else {}
        )
        # The stored relation keys the actor can hold, or None when undecided
        # (proposal 0019): a decidable arm outside it is not compiled.
        self.profile = profile
        self._operation = operation
        policy = operation.policy if operation is not None else None
        self._decidable_sets: dict[Key, bool] = policy.decidable_sets if policy else {}
        self._relevant: dict[Key, frozenset[Key]] = policy.relevant if policy else {}
        self._fields: dict[Key, tuple[ResolvedFieldBacking, ...]] = policy.fields if policy else {}
        self._constants: dict[Key, ResolvedConstBacking] = policy.constants if policy else {}
        self._attributes: dict[Key, ResolvedAttributeBacking] = policy.attributes if policy else {}
        self._set_components: dict[tuple[Any, ...], QuerySet[Any]] = {}
        self.even_exclusion_facts = even_exclusion_facts
        # Legacy fact placement; De Morgan and diagnostics also increment it,
        # so this counter's parity is not the policy's polarity.
        self._negated = 0
        self._wildcard_constraint = constraint
        self.subject_set_constraints = subject_set_constraints
        # Non-monotone UPPER flat convergence inputs accept no advisory facts.
        self._converging = 0
        # This compiler without the profile, built when first asked (``_left_out``).
        self._unprofiled: Compiler | None = None
        self.shape = operation.actor_shape if operation else actor_shape(self.program, actor, using)
        self.actor_identity = actor_identity
        if actor_identity is not None:
            # Named ids have separate concrete branches outside this compiler.
            self.shape = replace(self.shape, canonical=True, authenticated=True, named_id=None)
        # A memo hit can supply definitions registered before the current
        # target began. Keep their first-use order alongside the local Q.
        self._memo: dict[tuple[Any, ...], tuple[Q, _Dependencies | None]] = {}
        self._dependencies: _Dependencies | None = None
        self._sizing = False
        self._fixed_probes: frozenset[Key] = frozenset()
        # Querysets refer to this compiler's id sets. In particular a sizing
        # compiler and the one emitting the statement have separate memos.
        self._subjects: dict[tuple[Any, ...], QuerySet[Any]] = {}
        self._targets: dict[tuple[Any, ...], tuple[QuerySet[Any], _Dependencies | None]] = {}
        self._cte_tables: set[str] = operation.tables if operation else set()
        # The statement's id sets, in definition order, and by SQL and parameters.
        self._id_sets: _Dependencies = {}
        self._inline_target = False
        self._id_set_names: dict[bytes, CTE] = {}
        # The constant arms compiled as false at the lower bound, by identity:
        # the policy's own expression nodes.
        self._constant_arm_memo: dict[Key, tuple[PermExpr, ...]] = {}
        # The same, kept by the caller for every compiler of one policy and one
        # actor shape (``_Operation.compiler``): finding them compiles the whole
        # permission, and reads neither the actor's profile nor its id.
        self._arm_memo = arm_memo
        self._folded = frozenset(map(id, self.constant_arms(fold))) if fold else frozenset()
        self._fold = fold if self._folded else None

    def _cte_name(self, name: str) -> str:
        """A CTE name that no model table of the project already uses."""
        if not self._cte_tables:
            self._cte_tables.update(table_names())
        return safe_name(name, self._cte_tables)

    def _cte_queryset(self, cte: CTE) -> QuerySet[Any]:
        selected = cte.queryset()
        return QuerySet(model=selected.model, query=selected.query, using=self.using)

    # ---------- The statement and its id sets ----------

    def statement(self, rows: QuerySet[Any]) -> QuerySet[Any]:
        """Register id sets for the outermost SQL statement that embeds ``rows``.

        Every predicate the compiler built selects its id sets by name.  A
        compiler that builds several statements (an enumeration's branches)
        gives each one the id sets defined so far.
        """
        if not self._id_sets:
            return rows
        return ctes.attach(rows, tuple(self._id_sets.values()))

    def _ids(
        self, rows: QuerySet[Any], *, materialized: bool = False, existing_only: bool = False
    ) -> QuerySet[Any]:
        """An uncorrelated id set, selected from the CTE that defines it.

        A policy reaches the same id set from many arms: a permission referred
        to by several others, an arrow followed from several types.  Each
        distinct id set (its SQL and parameters) is one CTE of the statement
        (``statement``), registered after the id sets its rows select from.
        Nesting goes through names, not subqueries: Django resolves a
        selection from a name, not the id set, inside every enclosing
        ``filter()``, and SQLite's expression depth, which does not count a
        CTE's body, stays linear in an arrow chain's length.
        """
        if self._inline_target:
            # The keys builder needs the expanded fixed question before
            # SQL generation. A reused EXISTS body already has no ordering
            # and Django has sliced it to one row.
            return rows if rows.query.is_sliced else rows.order_by()
        body = rows.query.clone()
        # An id set has no order; Django 6.1 applies a model's default
        # ordering to a combined query, which an id projection cannot sort by.
        body.clear_ordering(force=True)
        try:
            sql, params = ctes.id_sql(body, self.using)
        except EmptyResultSet:
            # Django proves it empty in place, under the predicate it is in.
            return rows
        # None preserves the planner's default; False would force unrelated
        # id sets to inline (NOT MATERIALIZED), duplicating shared subplans.
        materialize = (
            True if materialized and connections[self.using].vendor == "postgresql" else None
        )
        # Materialization is part of the definition, not a relation's identity.
        # At.candidates distinguishes fenced conversion sets from nested operands.
        key = signature(sql, (tuple(params), materialize))
        cte = self._id_set_names.get(key)
        if cte is None:
            # Enumeration binds its values while building each separate root.
            # Keep its SQL stable without hashing the actor or clock into names.
            name_key = key if self.parametric else len(self._id_sets).to_bytes(8, "big")
            name = self._cte_name(id_name(name_key))
            previous = self._id_sets.get(name)
            if existing_only and (previous is None or previous.template != key):
                return rows
            # A replayed dependency can already be registered without a
            # local Django projection. Create that projection on first use.
            cte = CTE(
                QuerySet(model=rows.model, query=body, using=self.using),
                name=name,
            )
            # Check the full signature, even when the short name collides.
            if previous is not None and previous.template != key:
                raise SchemaError("Conflicting REBAC id-set CTE definitions")
            if previous is None:
                self._id_sets[name] = ctes.Definition(name, sql, tuple(params), key, materialize)
            self._id_set_names[key] = cte
        if self._dependencies is not None:
            self._dependencies[cte.name] = self._id_sets[cte.name]
        # A selection of ids has no order, the model's default one included.
        return self._cte_queryset(cte).order_by()

    def _in(
        self,
        expr: Expression | F | OuterRef,
        rows: QuerySet[Any],
        *,
        materialized: bool = False,
        converted: bool = False,
        slots: tuple[Any, ...] = (),
    ) -> Q:
        """Two-valued membership in an id set: a NULL reference is not a member."""
        ids = self._ids(rows, materialized=materialized)
        return self._membership(
            expr, ids, materialized=materialized, converted=converted, slots=slots
        )

    def _membership(
        self,
        expr: Expression | F | OuterRef,
        ids: QuerySet[Any],
        *,
        materialized: bool,
        converted: bool,
        slots: tuple[Any, ...] = (),
    ) -> Q:
        """``slots`` are the only values ``expr`` can take: the set keeps only
        them, at the membership rather than in the set's definition."""
        selected = ids.query.selected
        assert selected is not None and len(selected) == 1
        column = next(iter(selected))
        if slots:
            ids = ids.filter(In(F(column), list(slots)))
        if connections[self.using].vendor != "postgresql" or (
            isinstance(expr, (F, Col)) and (not converted or materialized)
        ):
            # Plain columns need no conversion guard. Keep IN's hashable set
            # and avoid pulling every nested endpoint join into the planner's
            # join search. Reject NULL at the projected column, after any
            # candidate conversion has been materialized once.
            return _and(_not_null(expr), Q(In(expr, ids.filter(**{f"{column}__isnull": False}))))
        # Equality rejects NULL on either side, including a failed conversion.
        # Its guard occurs once and membership stays two-valued under negation.
        return Q(Exists(ids.filter(Exact(F(column), _one_level_out(expr)))))

    # ---------- The actor's id, as a value or as a placeholder ----------

    def _wire(self) -> Any:
        if self.actor_identity is not None:
            return self.actor_identity.wire
        if self.parametric:
            return _Param(ACTOR_WIRE, models.TextField())
        return self.actor.subject_id

    def _native(self, model: type[models.Model], attr: str) -> Any:
        if self.actor_identity is not None:
            return self.actor_identity.native
        if self.parametric:
            _, field = model_identity_fields(model, attr)
            return _Param(ActorNative(field), field)
        return self.actor.subject_id

    def _canonical(self, model: type[models.Model], attr: str) -> bool:
        if self.shape.identity == (model, attr):
            return self.shape.canonical
        if self.actor_identity is not None:
            return False
        return identity_codec(model, attr).is_canonical(self.actor.subject_id, using=self.using)

    # ---------- Expression structure ----------

    def _tagged_inside(self, expr: PermExpr) -> bool:
        if self.tagged is None:
            return False
        if id(expr) in self.tagged.arms or id(expr) in self.tagged.sites:
            return True
        return isinstance(expr, PermBinOp) and (
            self._tagged_inside(expr.left) or self._tagged_inside(expr.right)
        )

    def _union_arms(self, expr: PermExpr) -> list[PermExpr]:
        """Expose untagged union structure while retaining tagged subtrees."""
        if (
            isinstance(expr, PermBinOp)
            and expr.op == "+"
            and (
                self.tagged is None
                or (id(expr) not in self.tagged.arms and id(expr) not in self.tagged.sites)
            )
        ):
            return self._union_arms(expr.left) + self._union_arms(expr.right)
        return [expr]

    # ---------- Entry points ----------

    def holds(self, key: Key, at: At, bound: Bound = Bound.LOWER) -> Q:
        assert not self.even_exclusion_facts or bound is Bound.LOWER
        if key[0] != at.resource_type:
            raise ValueError(f"{key!r} cannot be evaluated at {at.resource_type!r}")
        return self._holds(key, at, bound, {}, depth_possible=True)

    def has_recursion(self, key: Key) -> bool:
        return bool(
            self.program.recursive
            and not self.program.recursive.isdisjoint(self.program.reachable(key))
        )

    def constant_arms(self, key: Key) -> tuple[PermExpr, ...]:
        """The disjuncts of ``key`` that hold on every object of its type or on none.

        An arrow through, or a reference to, a relation that names a fixed
        object (``_fixed``) never reads the row. A permission of the same type that the
        union names contributes its own disjuncts. An operand of an
        intersection or an exclusion is not a disjunct: it decides nothing
        alone. Empty when ``key`` has no other disjunct, whose statement is
        these arms already, or holds outright for this actor's shape.
        """
        found = self._constant_arm_memo.get(key)
        if found is None:
            # Kept beyond this compiler only where no caveat verdict is in reach:
            # the permission compiled to find them reads the verdicts.
            shared = (
                self._arm_memo
                if self.verdicts is not None and getattr(self.verdicts, "empty", False)
                else None
            )
            found = shared.get(key) if shared is not None else None
            if found is None:
                found = self._find_constant_arms(key)
                if shared is not None:
                    shared[key] = found
            self._constant_arm_memo[key] = found
        return found

    def _find_constant_arms(self, key: Key) -> tuple[PermExpr, ...]:
        definition = self.schema.get_definition(key[0])
        permission = self.schema.get_permission(*key)
        if definition is None or permission is None:
            return ()
        relations = {relation.name: relation for relation in definition.relations}
        found: list[PermExpr] = []
        other = False
        seen = {key[1]}
        pending = self._union_arms(permission.expression)
        while pending:
            arm = pending.pop(0)
            if isinstance(arm, PermRef) and arm.name in ("authenticated", "anonymous"):
                if getattr(self.shape, arm.name):
                    # The permission holds on every object for this actor.
                    return ()
            elif isinstance(arm, PermArrow) and _fixed(relations.get(arm.via)):
                found.append(arm)
            elif isinstance(arm, PermRef) and arm.name in relations:
                if _fixed(relations[arm.name]):
                    found.append(arm)
                else:
                    other = True
            elif (
                isinstance(arm, PermRef)
                and (self.tagged is None or id(arm) not in self.tagged.arms)
                and (named := self.schema.get_permission(key[0], arm.name)) is not None
            ):
                # A permission of the same type at the same object: its own
                # disjuncts are this one's, unless an override tags the reference.
                if arm.name not in seen:
                    seen.add(arm.name)
                    pending.extend(self._union_arms(named.expression))
            elif not isinstance(arm, PermNil):
                other = True
        if not found or not other:
            return ()
        # Ask the ordinary compiler, including compound Boolean folds. Keep
        # its exploratory id sets out of the witness statement's owner.
        ordinary = Compiler(
            self.schema,
            self.actor,
            self.using,
            tagged=self.tagged,
            verdicts=self.verdicts,
            now=self.now,
            depth_limit=self.depth_limit,
            program=self.program,
            operation=self._operation,
            parametric=self.parametric,
        )
        at = At(key[0], Value("", output_field=models.TextField()), None, False)
        return () if is_true(ordinary.holds(key, at)) else tuple(found)

    def constant_types(self, key: Key, arm: PermExpr | None = None) -> tuple[str, ...]:
        """The resource types ``key``'s constant arms, or ``arm`` alone, name: what their decision reads."""
        definition = self.schema.get_definition(key[0])
        if definition is None:
            return ()
        relations = {relation.name: relation for relation in definition.relations}
        return tuple(
            sorted(
                {
                    relations[each.via if isinstance(each, PermArrow) else each.name]
                    .allowed_subjects[0]
                    .type
                    for each in (self.constant_arms(key) if arm is None else (arm,))
                    if isinstance(each, (PermArrow, PermRef))
                }
            )
        )

    def constant(self, key: Key, arm: PermExpr | None = None, *, inline: bool = False) -> Q:
        """Whether one of ``key``'s constant arms, or ``arm`` alone, holds: a predicate of no object.

        False when ``key`` has none to witness (``constant_arms``).
        """
        definition = self.schema.get_definition(key[0])
        if definition is None:
            return _FALSE
        # The arms read no object; the empty id stands for one.
        at = At(key[0], Value("", output_field=models.TextField()), None, False)
        previous = self._inline_target
        self._inline_target = previous or inline
        try:
            return _or(
                *(
                    self._expression(definition, each, at, Bound.LOWER, {}, depth_possible=True)
                    for each in (self.constant_arms(key) if arm is None else (arm,))
                )
            )
        finally:
            self._inline_target = previous

    def constant_target(self, question: tuple[str, str, str], *, inline: bool = False) -> Q:
        """A fixed target's lower bound, independent of any source row or arm tag.

        Called on an ordinary compiler with the root's verdicts and empty visits.
        Source filters stay with the arrow; this probe reads only its target.
        """
        type_, name, id_ = question
        self._inline_target = inline
        try:
            return self.holds((type_, name), At(type_, Value(id_), None, False))
        finally:
            self._inline_target = False

    def depth_unknown(self, key: Key, at: At) -> Q:
        """Whether an undecided case is undecided only because a cycle was cut.

        The caller has established that the upper bound holds and the lower
        one does not.  A recursive frontier may have widened the upper bound
        in a positive position, or narrowed the lower one after a subtraction
        swapped the bound: without the frontier the upper bound fails, or the
        lower one holds.
        """
        if not self.has_recursion(key):
            return _FALSE
        # The upper bound is negated here: compile both without the profile.
        self._negated += 1
        try:
            upper_without_depth = self._holds(key, at, Bound.UPPER, {}, depth_possible=False)
            lower_without_depth = self._holds(key, at, Bound.LOWER, {}, depth_possible=False)
        finally:
            self._negated -= 1
        return _or(_not(upper_without_depth), lower_without_depth)

    # ---------- Nodes ----------

    def _memo_key(
        self,
        key: Key,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        depth_possible: bool,
    ) -> tuple[Any, ...]:
        return (
            key,
            at,
            bound,
            self._path(key, visits),
            depth_possible,
            self._negated > 0,
            self._converging > 0,
            self._wildcard_constraint,
            self._inline_target,
            # F(identity) compares equal across different same-type rows. Only
            # the exact reference carrying this proof may reuse its predicate.
            self.point is not None and at.ref is self.point.ref,
        )

    def _existing_constant(self, question: tuple[str, str, str], *, repeated: bool) -> Q | None:
        """Share a live fixed predicate already reached inside a field target."""
        type_, name, id_ = question
        fixed = At(type_, Value(id_), None, False)
        entry = self._memo.get(self._memo_key((type_, name), fixed, Bound.LOWER, {}, True))
        if entry is None:
            return None
        found, _ = entry
        if repeated or connections[self.using].vendor == "postgresql":
            rows = self._fixed_rows(found)
            ids = self._ids(rows, existing_only=not repeated)
            if ids is not rows:
                return Q(Exists(ids))
        return found

    def _holds(
        self,
        key: Key,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        *,
        depth_possible: bool,
    ) -> Q:
        if key not in self.program.dependencies:
            return _FALSE
        memo = self._memo_key(key, at, bound, visits, depth_possible)
        entry = self._memo.get(memo)
        if entry is None:
            # A positive inherited witness selects the same denial-only
            # statement as an own witness: recheck its constant arms now.
            # Live-target membership remains owned by _subject_rows/the relation.
            outer = self._dependencies
            self._dependencies = {} if self.profile is not None else None
            try:
                found = (
                    self.constant(key)
                    if bound is Bound.LOWER and not self._converging and key in self.witnessed
                    else self._node(key, at, bound, visits, depth_possible=depth_possible)
                )
                entry = self._memo[memo] = _or(self._reflexive(key, at), found), self._dependencies
            finally:
                self._dependencies = outer
        found, dependencies = entry
        if self._dependencies is not None:
            if dependencies is None:
                self._dependencies = None
            else:
                self._dependencies.update(dependencies)
        return found

    def _covers(self, key: Key, bound: Bound) -> bool:
        """Whether a field arm to ``key`` is its link's existence test here:
        covered, positive, lower bound (``_target_ids``)."""
        return (
            bound is Bound.LOWER
            and not self._converging
            and not self._negated
            and key in self.covered
        )

    def _reflexive(self, key: Key, at: At) -> Q:
        """Reflexive relation/permission identity, also a seed in flattened paths."""
        if self._reflexive_key(key):
            return self._wire_equal(at, self._wire())
        return _FALSE

    def _reflexive_key(self, key: Key) -> bool:
        return self.shape.type == key[0] and self.shape.relation == key[1]

    def _path(self, key: Key, visits: Mapping[Key, int]) -> frozenset[tuple[Key, int]]:
        """What of the path to ``key`` its predicate depends on.

        Only the nodes in reach of ``key`` count: their visit counts, and the
        hops since each was seen or its recursive component entered (relative
        to the current hop, so two paths at different depths agree). A node
        reached from many arms then compiles once, to one predicate.
        """
        relevant = self._relevant.get(key)
        if relevant is None:
            program = self.program
            reach = program.reachable(key) | {key}
            relevant = self._relevant[key] = frozenset(
                [
                    *reach,
                    # Same broad-name projection as row_reach. These keys
                    # cannot be visit markers or policy nodes.
                    *((PROFILE_ANY, name) for _, name in reach),
                    *(("#seen", f"{node[0]}#{node[1]}") for node in reach),
                    *(
                        ("#entered", f"{first[0]}#{first[1]}")
                        for node in reach
                        if node in program.recursive
                        for first in (min(program.components[node]),)
                    ),
                ]
            )
        hops = visits.get(_HOPS, 0)
        return frozenset(
            (node, count if not node[0].startswith("#") else hops - count)
            for node, count in visits.items()
            if node in relevant
        )

    def _enter(self, key: Key, visits: Mapping[Key, int]) -> dict[Key, int] | None:
        """Enter a key at the current identity. None means the component's depth was exceeded."""
        count = visits.get(key, 0)
        hops = visits.get(_HOPS, 0)
        seen_at: Key = ("#seen", f"{key[0]}#{key[1]}")
        updated = dict(visits)
        if key in self.program.recursive:
            # The bound counts the relations followed since the component was
            # entered, whichever of its nodes they pass through.
            first = min(self.program.components[key])
            entered: Key = ("#entered", f"{first[0]}#{first[1]}")
            if hops - updated.setdefault(entered, hops) > self.depth_limit:
                return None
        if count > len(self.program.dependencies) + self.depth_limit + 1:
            raise SchemaError(f"Permission graph did not terminate at {key!r}")
        updated[key] = count + 1
        updated[seen_at] = hops
        return updated

    @staticmethod
    def _follow(visits: Mapping[Key, int]) -> dict[Key, int]:
        return {**visits, _HOPS: visits.get(_HOPS, 0) + 1}

    def _node(
        self,
        key: Key,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        *,
        depth_possible: bool,
    ) -> Q:
        count = visits.get(key, 0)
        hops = visits.get(_HOPS, 0)
        seen_at: Key = ("#seen", f"{key[0]}#{key[1]}")
        if count and (key in self.program.alias_cycles or visits.get(seen_at) == hops):
            # The node was already entered at this identity: no relation was
            # followed since.  Its positive least fixed point has no new path
            # on a revisit, in either bound.
            return _FALSE
        recursive = key in self.program.recursive
        if count == 0 and recursive:
            for flatten in (
                self._flat_usersets,
                self._flat_self_fk,
                self._flat_self_path,
                self._flat_self_tuple,
            ):
                # Only these UPPER forms test convergence. Narrowing their
                # base can remove the all-rows fallback, widening a negation.
                converging = (
                    bound is Bound.UPPER
                    and depth_possible
                    and flatten in (self._flat_self_path, self._flat_self_tuple)
                )
                self._converging += converging
                try:
                    flattened = flatten(key, at, bound, depth_possible=depth_possible)
                finally:
                    self._converging -= converging
                if flattened is not None:
                    return flattened
        updated = self._enter(key, visits)
        if updated is None:
            return _and(_truth(bound is Bound.UPPER and depth_possible), _not_null(at.ref))
        definition = self.schema.get_definition(key[0])
        if definition is None:
            return _FALSE
        found = member(definition, key[1])
        if isinstance(found, Relation):
            return self._relation(
                definition, found, at, bound, updated, depth_possible=depth_possible
            )
        if found is None:
            return _FALSE
        return self._expression(
            definition,
            found.expression,
            at,
            bound,
            updated,
            depth_possible=depth_possible,
        )

    # ---------- Recursion: flat forms ----------

    def _tuples(self, condition: Q | None = None, *, identity_probes: bool = False) -> Any:
        from ..models import active_relationship_model

        return cast(Any, active_relationship_model().objects.using(self.using))._read_projection(
            condition, identity_probes=identity_probes
        )

    def _live_q(self, with_expiration: bool, bound: Bound) -> Q:
        """A tuple row is not expired and its caveat is one this bound admits."""
        live = Q(expires_at__isnull=True)
        if with_expiration:
            live |= Q(expires_at__gt=self.now)
        if self.verdicts is not None:
            return live & self.verdicts.condition_q("", bound)
        if bound is Bound.LOWER:
            return live & Q(caveat_name="")
        return live

    def _live(self, rows: Any, relation: Relation, bound: Bound) -> Any:
        return rows.filter(self._live_q(relation.with_expiration, bound))

    def _closure(self, seed: QuerySet[Any], edges: Any, hops: int) -> QuerySet[Any]:
        """The wire ids within ``hops`` edges of ``seed``, in a finite recursive CTE."""
        if hops <= 0:
            return seed

        def body(cte: CTE) -> QuerySet[Any]:
            first = seed.annotate(_rebac_depth=Value(0, output_field=models.IntegerField()))
            depth = models.ExpressionWrapper(
                cte.col._rebac_depth, output_field=models.IntegerField()
            )
            step = (
                cte.join(edges, subject_id=cte.col.resource_id)
                .order_by()
                .values("resource_id")
                .annotate(_rebac_depth=depth + Value(1))
                .filter(_rebac_depth__lte=hops)
                .values("resource_id", "_rebac_depth")
            )
            return cast(QuerySet[Any], first.union(step))

        cte = ctes.recursive(body, name=self._cte_name("rebac_closure"), using=self.using)
        return cast(
            QuerySet[Any], with_cte(cte, select=self._cte_queryset(cte).values("resource_id"))
        )

    def _sets_closure(
        self, seed: QuerySet[Any], edges: Q, *, component: frozenset[Key], bound: Bound
    ) -> QuerySet[Any]:
        """Actor-side stored subject sets to a fixed point, data cycles included.

        The union drops rows already reached, so the recursion ends when no
        new set appears.
        """

        from ..models import active_relationship_model

        name = "rebac_sets" if len(component) == 1 else f"rebac_sets_{len(self._set_components)}"

        def body(cte: CTE) -> QuerySet[Any]:
            rows = cast(Any, active_relationship_model().objects.using(self.using))
            step: QuerySet[Any] = rows._wire_entering(
                cte, edges, upper_bound=bound is Bound.UPPER, component=component
            )
            # The layout owns the frontier's key, including any native identity
            # it needs to carry alongside the wire type/id/relation.
            return seed.values(*rows.frontier_fields(upper_bound=bound is Bound.UPPER)).union(step)

        cte = ctes.recursive(body, name=self._cte_name(name), using=self.using)
        return cast(QuerySet[Any], with_cte(cte, select=self._cte_queryset(cte)))

    def _not_converged(self, edges: Any, closure: QuerySet[Any], known: Q) -> Q:
        """Whether one more hop reaches an object the closure does not hold.

        When it does not, the closure is complete, data cycles included, and
        the upper bound equals the lower one.
        """
        ids = self._ids(closure)
        beyond = edges.filter(subject_id__in=ids).exclude(resource_id__in=ids)
        if known is not _FALSE:
            beyond = beyond.filter(_not(known))
        return Q(Exists(beyond))

    def _wire_membership(self, at: At, relation_rows: Any, closure: QuerySet[Any]) -> Q:
        """``at`` is one of the wire ids in ``closure``."""
        if at.key is None:
            return self._in(at.ref, closure)
        return self._tuple_membership(at, relation_rows, Q(resource_id__in=self._ids(closure)))

    def _self_arrows(
        self, key: Key, definition: Definition, arms: Sequence[PermExpr]
    ) -> list[PermArrow]:
        """The arms that lead back to ``key``: an arrow to the same permission
        through a relation that admits the key's own type.

        ``drive->read`` on a folder is not one of them, whatever its name: it
        reads another type.  A key that also recurses through other nodes has
        no flat form, so its component must be the key alone.
        """
        if self.program.components.get(key) != frozenset({key}):
            return []
        found = []
        for arm in arms:
            if not isinstance(arm, PermArrow) or arm.target != key[1]:
                continue
            relation = next((r for r in definition.relations if r.name == arm.via), None)
            if relation is not None and any(
                allowed.type == key[0] for allowed in relation.allowed_subjects
            ):
                found.append(arm)
        return found

    def _flat_usersets(
        self,
        key: Key,
        at: At,
        bound: Bound,
        *,
        depth_possible: bool,
    ) -> Q | None:
        """One exact, typed containment closure for a stored-relation component.

        Subject sets outside the component seed it through their ordinary
        predicates. Internal edges carry type, id and relation, so equal ids
        in different types or relations never become the same set.
        """
        if key not in self.program.stored_sets:
            return None
        component = self.program.components[key]
        if (
            self.profile is not None
            and not self._negated
            and all(
                node not in self.profile
                and (PROFILE_ANY, node[1]) not in self.profile
                and self._decidable_set(node)
                for node in component
            )
        ):
            return _FALSE
        memo = (
            component,
            bound,
            depth_possible,
            self._negated > 0,
            self._converging > 0,
            self._wildcard_constraint,
        )
        closure = self._set_components.get(memo)
        if closure is None:
            seeds = _FALSE
            edges = _FALSE
            for type_, name in sorted(component):
                definition = self.schema.get_definition(type_)
                assert definition is not None
                relation = member(definition, name)
                assert isinstance(relation, Relation) and relation.backing is None
                live = Q(resource_type=type_, relation=name) & self._live_q(
                    relation.with_expiration, bound
                )
                for allowed in relation.allowed_subjects:
                    shape = Q(
                        subject_type=allowed.type,
                        subject_relation=allowed.relation,
                        caveat_name=allowed.with_caveat,
                    )
                    if allowed.wildcard:
                        shape &= Q(subject_id="*")
                        admitted = _truth(
                            self.shape.type == allowed.type
                            and (
                                (self._wildcard_constraint and self.subject_set_constraints)
                                or not self.shape.relation
                            )
                        )
                    else:
                        shape &= ~Q(subject_id="*")
                        if allowed.id:
                            shape &= Q(subject_id=allowed.id)
                        target = allowed.type, allowed.relation
                        if allowed.relation and target not in component:
                            admitted = self._holds(
                                target,
                                At(allowed.type, F("subject_id"), None, False),
                                bound,
                                {},
                                depth_possible=depth_possible,
                            )
                        else:
                            # Direct membership includes a tuple naming the
                            # actor's set: that set is the closure's starting node.
                            admitted = _and(
                                _truth(
                                    self.shape.type == allowed.type
                                    and self.shape.relation == allowed.relation
                                ),
                                Q(subject_id=self._wire()),
                            )
                        if allowed.relation and target in component:
                            edges = _or(edges, _and(live, shape))
                    seeds = _or(seeds, _and(live, shape, admitted))
            if seeds is _FALSE:
                return _FALSE
            columns = ("resource_type", "resource_id", "relation")
            closure = self._sets_closure(
                self._tuples(seeds, identity_probes=True).order_by().values(*columns),
                edges,
                component=component,
                bound=bound,
            )
            self._set_components[memo] = closure
        # A singleton component emits only this type/relation, in both its
        # seeds and recursive steps. Filtering those constant columns again
        # makes PostgreSQL underestimate the closure and rescan it in child
        # scopes. Upper bounds retain the smaller estimate:
        # anti-membership then probes banned tuples instead of scanning all
        # candidates for every caller. Multi-relation selections are required.
        selected = closure
        if len(component) > 1 or bound is Bound.UPPER:
            selected = selected.filter(resource_type=key[0], relation=key[1])
        selected = selected.values("resource_id")
        every = self._tuples().filter(resource_type=key[0], relation=key[1])
        return self._wire_membership(at, every, selected)

    def _self_fk(
        self, key: Key
    ) -> (
        tuple[
            Definition,
            list[PermExpr],
            ResolvedFieldBacking,
            type[models.Model],
            str,
            models.Field[Any, Any],
        ]
        | None
    ):
        """The parts of ``p = base + parent->p`` over a self foreign key, if ``key`` is one."""
        definition = self.schema.get_definition(key[0])
        permission = self.schema.get_permission(*key)
        model = model_for_resource_type(key[0])
        if definition is None or permission is None or model is None:
            return None
        arms = self._union_arms(permission.expression)
        recursive = self._self_arrows(key, definition, arms)
        if len(recursive) != 1 or len(arms) < 2 or self._tagged_inside(recursive[0]):
            return None
        recursive_arm = recursive[0]
        base = [arm for arm in arms if arm is not recursive_arm]
        relation = next((r for r in definition.relations if r.name == recursive_arm.via), None)
        if relation is None or not isinstance(relation.backing, FieldBinding):
            return None
        declaration = definition.resource_type, relation.name
        resolved_arms = self._fields.get(declaration) or resolve_field_backing(definition, relation)
        if len(resolved_arms) != 1:
            return None
        self._fields[declaration] = resolved_arms
        (resolved,) = resolved_arms
        if (
            resolved.source_model is not model
            or resolved.target_model is not model
            or resolved.filters
            or "__" in resolved.path
            or not isinstance(resolved.field, (models.ForeignKey, models.OneToOneField))
        ):
            return None
        identity = resource_id_attr(model)
        _, field = model_identity_fields(model, identity)
        return definition, base, resolved, model, identity, field

    def _flat_self_fk(
        self,
        key: Key,
        at: At,
        bound: Bound,
        *,
        depth_possible: bool,
    ) -> Q | None:
        """A parent->same-permission cycle over a self foreign key.

        A row inherits when one of its ancestors holds the base.  The
        ancestors are a chain of joins on the parent column and the base is
        tested once, against all of them: the statement names the base once
        whatever the bound.  Tuple grants on a rowless object still
        contribute at depth zero.
        """
        parts_of = self._self_fk(key)
        if parts_of is None:
            return None
        definition, base, resolved, model, identity, field = parts_of
        row_at = At(key[0], F(identity), field, True)
        inside = {key: 1}

        def base_at(where: At) -> list[Q]:
            return [
                self._reflexive(key, where),
                *self._arms(definition, base, where, bound, inside, depth_possible),
            ]

        own_row = at.row and model_for_resource_type(at.resource_type) is model and at.key is field
        # The holders are looked up by key, a row and its ancestors at a time,
        # so their base is a plain disjunction: each arm is decided once.
        base_row = _or(*base_at(row_at))
        if base_row is _TRUE:
            return _TRUE
        # An object without a row inherits nothing; it holds its own base only.
        parts = [] if own_row else base_at(at)
        if any(part is _TRUE for part in parts):
            return _TRUE
        source = model._base_manager.using(self.using)
        inherits = _FALSE
        if base_row is not _FALSE:
            # The parent column holds a value of the key's target field, at
            # every level of the chain.  The chain starts at the row itself.
            parent = cast("models.ForeignKey[Any, Any]", resolved.field)
            target = parent.target_field.name
            chain = [
                OuterRef(target),
                *(
                    OuterRef("__".join([resolved.path] * (hops - 1) + [parent.attname]))
                    for hops in range(1, self.depth_limit + 1)
                ),
            ]
            # The lookup is spelled out: where the key is itself a relation
            # (the parent link of a multi-table child), Django's ``__in`` on
            # the field name converts every list entry as a plain value and
            # refuses an expression.
            ancestors = Q(In(F(target), chain))
            if parent.target_field.null:
                # NULL never equals an entry in the ancestor IN list. Keep
                # this row's base, keyed by identity, without matching other
                # rows whose nullable target also happens to be NULL.
                ancestors |= Q(**{identity: OuterRef(identity), f"{target}__isnull": True})
            inherits = Q(Exists(source.filter(ancestors).filter(base_row)))
        # A profile can erase every grant, but not the undecided frontier.
        if bound is Bound.UPPER and depth_possible:
            deep_path = "__".join([resolved.path] * (self.depth_limit + 1))
            inherits = inherits | Q(**{f"{deep_path}__isnull": False})
        if own_row:
            return inherits
        if inherits is not _FALSE:
            parts.append(self._model_membership(at, source.filter(inherits), model, identity))
        return self._union(at, parts)

    def _flat_self_path(
        self,
        key: Key,
        at: At,
        bound: Bound,
        *,
        depth_possible: bool,
    ) -> Q | None:
        """A parent->same-permission cycle over any backed path to the same model.

        A many-to-many or reverse path has no single ancestor chain, so the
        rows that inherit are a closure: the rows that hold the base, then
        the rows whose path reaches the level below.
        """
        definition = self.schema.get_definition(key[0])
        permission = self.schema.get_permission(*key)
        model = model_for_resource_type(key[0])
        if definition is None or permission is None or model is None:
            return None
        arms = self._union_arms(permission.expression)
        recursive = self._self_arrows(key, definition, arms)
        if len(recursive) != 1 or len(arms) < 2 or self._tagged_inside(recursive[0]):
            return None
        arm = recursive[0]
        base = [other for other in arms if other is not arm]
        relation = next((r for r in definition.relations if r.name == arm.via), None)
        if relation is None or not isinstance(relation.backing, FieldBinding):
            return None
        declaration = definition.resource_type, relation.name
        resolved_arms = self._fields.get(declaration) or resolve_field_backing(definition, relation)
        if len(resolved_arms) != 1:
            return None
        self._fields[declaration] = resolved_arms
        (resolved,) = resolved_arms
        if (
            resolved.generic is not None
            or resolved.source_model is not model
            or resolved.target_model is not model
            or resolved.allowed.relation
        ):
            return None
        identity = resource_id_attr(model)
        _, scalar = model_identity_fields(model, identity)
        row_at = At(key[0], F(identity), scalar, True)
        inside = {key: 1}

        def base_at(where: At) -> list[Q]:
            return [
                self._reflexive(key, where),
                *[
                    self._expression(
                        definition, other, where, bound, inside, depth_possible=depth_possible
                    )
                    for other in base
                ],
            ]

        parts = base_at(at)
        if any(part is _TRUE for part in parts):
            return _TRUE
        base_row = self._union(row_at, base_at(row_at))
        if base_row is _FALSE:
            return self._union(at, parts)
        source = model._base_manager.using(self.using)
        seed = source.filter(base_row).order_by().values_list(identity, flat=True)
        target_path = resolved.target_values_path()

        def reaching(level: QuerySet[Any]) -> QuerySet[Any]:
            # Filters and the path share one filter call, hence one join.
            return (
                source.filter(Q(**resolved.filters) & Q(**{f"{target_path}__in": self._ids(level)}))
                .order_by()
                .values_list(identity, flat=True)
            )

        if bound is Bound.LOWER and self._finite_path(model, identity, scalar, resolved, source):

            def path_rows(cte: CTE) -> QuerySet[Any]:
                first = (
                    reaching(seed)
                    .values("pk")
                    .annotate(_rebac_depth=Value(1, output_field=models.IntegerField()))
                )
                previous = models.ExpressionWrapper(cte.col.pk, output_field=scalar)
                depth = models.ExpressionWrapper(
                    cte.col._rebac_depth, output_field=models.IntegerField()
                )
                step = (
                    cte.join(source, Q(**resolved.filters), **{target_path: previous})
                    .values("pk")
                    .annotate(_rebac_depth=depth + Value(1))
                    .filter(_rebac_depth__lte=self.depth_limit)
                    .order_by()
                    .values("pk", "_rebac_depth")
                )
                # Django restores a model's default ordering on a combinator
                # query; a CTE body carries none.
                return cast(QuerySet[Any], first.union(step).order_by())

            cte = ctes.recursive(path_rows, name=self._cte_name("rebac_path"), using=self.using)
            reached = self._cte_queryset(cte).values("pk")
            # ``reached`` reads the CTE of the query it is nested in.
            members = with_cte(cte, select=source.filter(pk__in=reached))
            parts.append(self._model_membership(at, members, model, identity))
            return self._union(at, parts)
        closure = seed
        for _ in range(self.depth_limit - 1):
            closure = seed.union(reaching(closure))
        inherits = reaching(closure)
        parts.append(
            self._model_membership(
                at, source.filter(**{f"{identity}__in": self._ids(inherits)}), model, identity
            )
        )
        if bound is Bound.UPPER and depth_possible:
            # One more hop that reaches a row outside the closure and its
            # inheritors means the closure has not converged.
            known = seed.union(inherits)
            beyond = reaching(inherits).exclude(**{f"{identity}__in": self._ids(known)})
            parts.append(_and(Q(Exists(beyond)), _not_null(at.ref)))
        return self._union(at, parts)

    def _finite_path(
        self,
        model: type[models.Model],
        identity: str,
        scalar: models.Field[Any, Any],
        resolved: ResolvedFieldBacking,
        source: QuerySet[Any],
    ) -> bool:
        """Whether a lower-bound path recursion lowers to a finite recursive CTE.

        The CTE carries the row's integer primary key and joins it back to the
        path's column, so both must be plain columns of stock integer fields
        compared by Django's own lookups, reached through forward keys only.
        """
        query_field = integer_primary_key(model, identity)
        if not (
            self.depth_limit > 1
            and query_field is not None
            and identity != "_rebac_depth"
            and connections[self.using].vendor in ("postgresql", "sqlite")
        ):
            return False
        forward = True

        def hop(_model: type[models.Model], field: object, _prefix: str) -> None:
            nonlocal forward
            forward = forward and type(field) in (models.ForeignKey, models.OneToOneField)

        _relation_path(model, resolved.path, visit=hop)
        if not forward or not resolved.targets_identity_directly():
            return False
        inspected = source.all().query
        own = inspected.resolve_ref(identity)
        target = inspected.resolve_ref(resolved.target_values_path())
        if type(own) is not Col or type(target) is not Col:
            return False
        target_field = target.target
        if not (
            own.target is query_field
            and own.output_field is scalar
            and (
                (target_field is query_field and target.output_field is scalar)
                or (
                    isinstance(target_field, models.ForeignKey)
                    and type(target_field) in (models.ForeignKey, models.OneToOneField)
                    and target_field is resolved.field
                    and target_field.target_field is query_field
                    and (target.output_field is scalar or target.output_field is target_field)
                )
            )
        ):
            return False
        for compared in (scalar, query_field, target.output_field):
            exact, membership = (
                (RelatedExact, RelatedIn)
                if isinstance(compared, (models.ForeignKey, models.OneToOneField))
                else (IntegerFieldExact, In)
            )
            if (
                compared.get_lookup("exact") is not exact
                or compared.get_lookup("in") is not membership
            ):
                return False
        return True

    def _flat_self_tuple(
        self,
        key: Key,
        at: At,
        bound: Bound,
        *,
        depth_possible: bool,
    ) -> Q | None:
        """A parent->same-permission cycle over a stored relation.

        The seed is the resources of the edges whose subject holds the base;
        the closure follows the edges from there.  The base is evaluated at
        the edge's subject, so it may be any expression.  Subjects of the
        relation that have another type do not recurse: the arrow through
        them is one more arm of the base.
        """
        definition = self.schema.get_definition(key[0])
        permission = self.schema.get_permission(*key)
        if definition is None or permission is None:
            return None
        arms = self._union_arms(permission.expression)
        recursive = self._self_arrows(key, definition, arms)
        if len(recursive) != 1 or len(arms) < 2 or self._tagged_inside(recursive[0]):
            return None
        arm = recursive[0]
        base = [other for other in arms if other is not arm]
        relation = next((r for r in definition.relations if r.name == arm.via), None)
        if relation is None or relation.backing is not None:
            return None
        same = [allowed for allowed in relation.allowed_subjects if allowed.type == key[0]]
        other_types = [allowed for allowed in relation.allowed_subjects if allowed.type != key[0]]
        if not same or any(allowed.wildcard for allowed in same):
            return None
        inside = {key: 1}

        def base_at(where: At) -> Q:
            parts = [
                self._expression(
                    definition, other, where, bound, inside, depth_possible=depth_possible
                )
                for other in base
            ]
            parts.append(self._reflexive(key, where))
            if other_types:
                parts.append(
                    self._stored_relation(
                        definition,
                        relation,
                        where,
                        bound,
                        inside,
                        arm.target,
                        depth_possible,
                        only=other_types,
                    )
                )
            return self._union(where, parts)

        point = base_at(at)
        if point is _TRUE:
            return _TRUE
        every = self._tuples().filter(resource_type=key[0], relation=relation.name)
        # An arrow follows the subject's object, whatever relation suffix the
        # edge carries, so every declared shape of the own type is an edge.
        variants = _FALSE
        for allowed in same:
            shape = Q(subject_relation=allowed.relation, caveat_name=allowed.with_caveat)
            if allowed.id:
                shape &= Q(subject_id=allowed.id)
            variants = _or(variants, shape)
        edges = self._live(
            every.filter(variants, subject_type=key[0]).exclude(subject_id="*"),
            relation,
            bound,
        )
        seed = base_at(At(key[0], F("subject_id"), None, False))
        if seed is _FALSE:
            return point
        if at.key is None and _one_object(at.ref) and bound is Bound.LOWER:
            # One object: follow the edges from it.  What it reaches is small,
            # each level is one lookup by resource, and the base is named once.
            holders = edges if seed is _TRUE else edges.filter(seed)
            if self.depth_limit <= 1:
                return _or(point, Q(Exists(holders.filter(self._from(at, None)))))
            if self._forward_recursion(edges):

                def reached_rows(cte: CTE) -> QuerySet[Any]:
                    first = (
                        edges.filter(resource_id=at.ref)
                        .order_by()
                        .values("subject_id")
                        .annotate(_rebac_depth=Value(1, output_field=models.IntegerField()))
                    )
                    depth = models.ExpressionWrapper(
                        cte.col._rebac_depth, output_field=models.IntegerField()
                    )
                    step = (
                        cte.join(edges, resource_id=cte.col.subject_id)
                        .order_by()
                        .values("subject_id")
                        .annotate(_rebac_depth=depth + Value(1))
                        .filter(_rebac_depth__lt=self.depth_limit)
                        .values("subject_id", "_rebac_depth")
                    )
                    return cast(QuerySet[Any], first.union(step))

                cte = ctes.recursive(
                    reached_rows, name=self._cte_name("rebac_reached"), using=self.using
                )
                # The complete closure starts at a statement constant; only
                # its recursive step reads the local CTE. Share the enclosing
                # id set, keeping that helper inside its definition.
                reached_cte = self._ids(
                    with_cte(cte, select=self._cte_queryset(cte).values("subject_id"))
                )
                matched = holders.filter(self._from(at, reached_cte))
                return _or(point, Q(Exists(matched)))
            reached: QuerySet[Any] | None = None
            for _ in range(self.depth_limit - 1):
                reached = self._ids(
                    edges.filter(self._from(at, reached)).order_by().values("subject_id")
                )
            return _or(point, Q(Exists(holders.filter(self._from(at, reached)))))
        closure = self._closure(
            (edges if seed is _TRUE else edges.filter(seed)).order_by().values("resource_id"),
            edges,
            self.depth_limit - 1,
        )
        result = _or(point, self._wire_membership(at, every, closure))
        if bound is Bound.UPPER and depth_possible:
            # Negated by the convergence test: compiled without the profile.
            self._negated += 1
            try:
                known = base_at(At(key[0], F("resource_id"), None, False))
            finally:
                self._negated -= 1
            if known is not _TRUE:
                result = _or(
                    result, _and(self._not_converged(edges, closure, known), _not_null(at.ref))
                )
        return result

    def _forward_recursion(self, edges: Any) -> bool:
        """Whether tuple edges followed from one object lower to a recursive CTE.

        Both wire columns must be plain text columns of one collation, so the
        CTE's subject id compares with the next edge's resource id unchanged.
        """
        if connections[self.using].vendor not in ("postgresql", "sqlite"):
            return False
        columns = tuple(edges.query.resolve_ref(name) for name in ("resource_id", "subject_id"))
        if not all(
            type(column) is Col and column.output_field is column.target for column in columns
        ):
            return False
        resource_field, subject_field = (column.output_field for column in columns)
        return (
            type(resource_field) in (models.CharField, models.TextField)
            and type(subject_field) in (models.CharField, models.TextField)
            and resource_field.db_collation == subject_field.db_collation
        )

    @staticmethod
    def _from(at: At, reached: QuerySet[Any] | None) -> Q:
        """An edge leaves ``at`` or an object already reached from it."""
        step = Q(resource_id=at.ref)
        if reached is not None:
            step |= Q(resource_id__in=reached)
        return step

    # ---------- Expressions ----------

    def _expression(
        self,
        definition: Definition,
        expr: PermExpr,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        *,
        depth_possible: bool,
    ) -> Q:
        type_ = definition.resource_type
        if bound is Bound.LOWER and not self._converging and id(expr) in self._folded:
            # A constant arm known not to hold: it would hold on every object
            # or none, so it holds on none.
            return _FALSE
        if isinstance(expr, PermNil):
            result = _FALSE
        elif isinstance(expr, PermRef):
            if is_builtin_reference(expr.name):
                result = _truth(
                    self.shape.authenticated
                    if expr.name == "authenticated"
                    else self.shape.anonymous
                )
            else:
                result = self._holds(
                    (type_, expr.name),
                    at,
                    bound,
                    visits,
                    depth_possible=depth_possible,
                )
        elif isinstance(expr, PermArrow):
            relation = next((r for r in definition.relations if r.name == expr.via), None)
            result = (
                self._relation(
                    definition,
                    relation,
                    at,
                    bound,
                    visits,
                    target=expr.target,
                    depth_possible=depth_possible,
                )
                if relation is not None
                else _FALSE
            )
        elif isinstance(expr, PermBinOp):
            tag = self.tagged.sites.get(id(expr)) if self.tagged is not None else None
            live = _before(self.now, tag.deadline) if tag is not None and tag.deadline else None
            if expr.op == "+":
                arms, tagged = self._selected_union_arms(definition, expr, bound, visits)
                result = self._union(
                    at,
                    self._arms(
                        definition,
                        self._group_union_arms(definition, arms, bound, visits)
                        if not tagged
                        else arms,
                        at,
                        bound,
                        visits,
                        depth_possible,
                    ),
                )
            elif expr.op == "&":
                previous_constraint = self._wildcard_constraint
                try:
                    left = self._expression(
                        definition, expr.left, at, bound, visits, depth_possible=depth_possible
                    )
                    self._wildcard_constraint = True
                    right = self._expression(
                        definition, expr.right, at, bound, visits, depth_possible=depth_possible
                    )
                finally:
                    self._wildcard_constraint = previous_constraint
                result = _and(left, _or(right, _not(live)) if live is not None else right)
            elif expr.op == "-":
                left = self._expression(
                    definition, expr.left, at, bound, visits, depth_possible=depth_possible
                )
                anti = (
                    _FALSE
                    if (left is _FALSE or left is _BOUND) and live is None
                    else self._anti_expression(
                        definition,
                        expr.right,
                        at,
                        bound.opposite(),
                        visits,
                        depth_possible=depth_possible,
                    )
                )
                if left is _BOUND and live is None:
                    # Nothing to take away from what never holds.
                    result = _BOUND
                else:
                    result = _and(left, _or(anti, _not(live)) if live is not None else anti)
            else:
                raise SchemaError(f"Unknown permission operator {expr.op!r}")
        else:
            raise TypeError(f"Unknown permission expression {type(expr).__name__}")
        arm = self.tagged.arms.get(id(expr)) if self.tagged is not None else None
        if arm is not None and arm.deadline:
            return _and(result, _before(self.now, arm.deadline))
        return result

    def _selected_union_arms(
        self,
        definition: Definition,
        expr: PermBinOp,
        bound: Bound,
        visits: Mapping[Key, int],
    ) -> tuple[Sequence[PermExpr], bool]:
        """Apply a pinned selection before grouping. A tagged union keeps its boundary."""
        type_ = definition.resource_type
        arms = self._union_arms(expr)
        tagged = len(arms) == 1
        if tagged:
            # A tagged union: its own tag applies below, its operands here.
            arms = [expr.left, expr.right]
        if (
            bound is Bound.LOWER
            and not self._converging
            and (self._negated == 0 or self.even_exclusion_facts)
            and True in self.answers.values()
        ):
            # Disjuncts as in _find_constant_arms, restricted to untagged
            # nonrecursive aliases; never across & or - boundaries.
            # Keep the alias visits for the target-path proof, since
            # the ordinary arm would have entered those nodes first.
            pending = [(arm, dict(visits)) for arm in arms]
            seen: set[str] = set()
            selected: PermArrow | None = None
            while pending:
                candidate, path = pending.pop(0)
                if id(candidate) in self._folded:
                    continue
                if isinstance(candidate, PermRef):
                    key = (type_, candidate.name)
                    if (
                        candidate.name not in seen
                        and not (self.tagged is not None and id(candidate) in self.tagged.arms)
                        and not (
                            path.get(key, 0)
                            and (
                                key in self.program.alias_cycles
                                or path.get(("#seen", f"{type_}#{candidate.name}"))
                                == path.get(_HOPS, 0)
                            )
                        )
                        # Keep recursive aliases at the ordinary bounded
                        # compiler; reach selection does not open them.
                        and key not in self.program.recursive
                        and (named := self.schema.get_permission(*key)) is not None
                    ):
                        seen.add(candidate.name)
                        pending.extend(
                            (arm, {**path, key: path.get(key, 0) + 1})
                            for arm in self._union_arms(named.expression)
                        )
                    continue
                if not isinstance(candidate, PermArrow):
                    continue
                relation = next((r for r in definition.relations if r.name == candidate.via), None)
                if relation is None or not _fixed(relation):
                    continue
                declaration = definition.resource_type, relation.name
                resolved = self._constants.get(declaration) or resolve_const_backing(
                    definition, relation
                )
                if resolved is None or relation.allowed_subjects[0].with_caveat:
                    continue
                self._constants[declaration] = resolved
                target_key = (resolved.target_resource_type, candidate.target)
                if (
                    self.answers.get((*target_key, resolved.target_id)) is not True
                    or self._path(target_key, path)
                    or (
                        self.witnessed
                        and self.witnessed.intersection(
                            self.program.reachable(target_key) | {target_key}
                        )
                    )
                ):
                    # A stale inherited choice can make this target's
                    # recheck narrower than its fresh ordinary probe.
                    continue
                source = self.tagged.arms.get(id(candidate)) if self.tagged is not None else None
                if (
                    source is not None
                    and source.deadline is not None
                    and not any(
                        ahead and deadline <= source.deadline for deadline, ahead in self.fence
                    )
                ):
                    # Proposal 0026, G5: a true target cannot drop a live
                    # sibling beside an expired source override.
                    continue
                selected = candidate
                break
            if selected is not None:
                outright = self._true_unions.get(id(expr))
                if outright is None:
                    # As in _find_constant_arms, ask an ordinary compiler
                    # at an empty identity. Its exploratory id sets must
                    # never become definitions of this statement.
                    ordinary = Compiler(
                        self.schema,
                        self.actor,
                        self.using,
                        tagged=self.tagged,
                        verdicts=self.verdicts,
                        now=self.now,
                        depth_limit=self.depth_limit,
                        program=self.program,
                        operation=self._operation,
                        parametric=self.parametric,
                    )
                    empty = At(type_, Value("", output_field=models.TextField()), None, False)
                    outright = self._true_unions[id(expr)] = is_true(
                        ordinary._expression(
                            definition, expr, empty, Bound.LOWER, {}, depth_possible=True
                        )
                    )
                if not outright:
                    # Compile the actual arm, retaining its source tag,
                    # target membership and this expression's outer tag.
                    arms = [selected]
        return arms, tagged

    def _group_union_arms(
        self,
        definition: Definition,
        arms: Sequence[PermExpr],
        bound: Bound,
        visits: Mapping[Key, int],
    ) -> list[PermExpr | _StoredUnion]:
        """Group direct operands only, after each relation's profile pruning."""
        groups: dict[
            tuple[str, frozenset[AllowedSubject], bool, frozenset[AllowedSubject]],
            list[tuple[int, Relation, tuple[AllowedSubject, ...]]],
        ] = {}
        for index, arm in enumerate(arms):
            if (
                not isinstance(arm, PermRef)
                or is_builtin_reference(arm.name)
                or self._tagged_inside(arm)
            ):
                continue
            key = definition.resource_type, arm.name
            relation = member(definition, arm.name)
            if (
                not isinstance(relation, Relation)
                or relation.backing is not None
                or key not in self.program.single_union_uses
                or key in self.program.recursive
                or key in self.witnessed
                or visits.get(key, 0)
                or self._reflexive_key(key)
            ):
                continue
            subjects = self._profile_subjects(definition, relation, bound, None)
            if not subjects:
                continue
            # Requiring equal complete declarations is a policy choice, even
            # when pruning leaves equal subsets. The surviving shapes must
            # also match; one member's profile cannot stand for another's.
            group = (
                definition.resource_type,
                frozenset(relation.allowed_subjects),
                relation.with_expiration,
                frozenset(subjects),
            )
            groups.setdefault(group, []).append((index, relation, subjects))
        replacements: dict[int, _StoredUnion] = {}
        removed: set[int] = set()
        for (_, _, expiration, _), entries in sorted(
            groups.items(), key=lambda item: item[1][0][0]
        ):
            if len(entries) < 2:
                continue
            first, _, subjects = entries[0]
            replacements[first] = _StoredUnion(
                tuple(sorted((entry[1] for entry in entries), key=lambda relation: relation.name)),
                subjects,
                expiration,
            )
            removed.update(entry[0] for entry in entries[1:])
        return [
            replacements[index] if index in replacements else arm
            for index, arm in enumerate(arms)
            if index not in removed
        ]

    def _arms(
        self,
        definition: Definition,
        arms: Sequence[PermExpr | _StoredUnion],
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        depth_possible: bool,
    ) -> list[Q]:
        """The arms of a union, compiled until one holds outright.

        Builtins and arrows through a fixed object (``_fixed``) come first:
        they fold to a decision (a member of the admin role), and when one
        holds nothing else is compiled.
        """

        def constant(arm: PermExpr | _StoredUnion) -> bool:
            if not isinstance(arm, PermArrow):
                return isinstance(arm, PermRef) and arm.name in ("authenticated", "anonymous")
            return _fixed(next((r for r in definition.relations if r.name == arm.via), None))

        parts: list[Q] = []
        for arm in sorted(arms, key=lambda arm: not constant(arm)):
            if isinstance(arm, _StoredUnion):
                part = self._relation(
                    definition, arm, at, bound, visits, depth_possible=depth_possible
                )
            else:
                # A polymorphic arrow is the same union as its per-type spelling.
                # Give each type to this union, without an intervening id set.
                arrow_parts = self._arrow_parts(
                    definition, arm, at, bound, visits, depth_possible=depth_possible
                )
                if arrow_parts is not None:
                    parts.extend(arrow_parts)
                    if any(part is _TRUE for part in parts):
                        return [_TRUE]
                    continue
                part = self._expression(
                    definition, arm, at, bound, visits, depth_possible=depth_possible
                )
            if part is _TRUE:
                return [_TRUE]
            parts.append(part)
        return parts

    def _anti_expression(
        self,
        definition: Definition,
        expr: PermExpr | _StoredUnion,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        *,
        depth_possible: bool,
    ) -> Q:
        """De Morgan's rule gives one anti-join per disjunct, never NOT IN."""
        self._negated += 1
        previous_constraint = self._wildcard_constraint
        self._wildcard_constraint = True
        try:
            return self._negation(definition, expr, at, bound, visits, depth_possible)
        finally:
            self._negated -= 1
            self._wildcard_constraint = previous_constraint

    def _negation(
        self,
        definition: Definition,
        expr: PermExpr | _StoredUnion,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        depth_possible: bool,
    ) -> Q:
        arms = [] if isinstance(expr, _StoredUnion) else self._union_arms(expr)
        if len(arms) > 1:
            return _and(
                *(
                    self._anti_expression(
                        definition, arm, at, bound, visits, depth_possible=depth_possible
                    )
                    for arm in self._group_union_arms(definition, arms, bound, visits)
                )
            )
        if at.row and model_for_resource_type(at.resource_type) is None:
            return _TRUE
        inner = at if at.row else At(at.resource_type, _one_level_out(at.ref), at.key, False)
        positives: list[Q] | None
        if isinstance(expr, _StoredUnion):
            positives = [
                self._relation(
                    definition, expr, inner, bound, visits, depth_possible=depth_possible
                )
            ]
        else:
            positives = self._arrow_parts(
                definition, expr, inner, bound, visits, depth_possible=depth_possible
            )
            if positives is None:
                positives = [
                    self._expression(
                        definition, expr, inner, bound, visits, depth_possible=depth_possible
                    )
                ]
        return _and(*(self._anti_predicate(at, positive) for positive in positives))

    def _anti_predicate(self, at: At, positive: Q) -> Q:
        if positive is _TRUE or positive is _FALSE or positive is _BOUND:
            return _not(positive)
        rows: Any
        if at.row:
            model = model_for_resource_type(at.resource_type)
            assert model is not None
            identity = resource_id_attr(model)
            rows = (
                model._base_manager.using(self.using)
                .filter(**{identity: OuterRef(identity)})
                .filter(
                    Q(Coalesce(positive, False, output_field=models.BooleanField()))
                    if at.restricted
                    else positive
                )
            )
        else:
            from ..models.generation import SchemaGeneration

            rows = SchemaGeneration.objects.using(self.using).filter(pk=1).filter(positive)
        return ~Q(Exists(rows))

    def _union(self, at: At, parts: Sequence[Q]) -> Q:
        """Normalize a row disjunction to one semi-join over a UNION of ids."""
        kept = _one_bound([part for part in parts if part is not _FALSE])
        if any(part is _TRUE for part in kept):
            return _TRUE
        if not kept:
            return _FALSE
        if len(kept) == 1:
            return kept[0]
        model = model_for_resource_type(at.resource_type)
        if not at.row or model is None or at.restricted:
            return _or(*kept)
        identity = resource_id_attr(model)
        source = model._base_manager.using(self.using)
        ids = [source.filter(part).order_by().values_list(identity, flat=True) for part in kept]
        return self._in(at.ref, ids[0].union(*ids[1:]), slots=at.slots)

    # ---------- Relations ----------

    def _arrow_parts(
        self,
        definition: Definition,
        expr: PermExpr | Relation | _StoredUnion,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        *,
        target: str | None = None,
        depth_possible: bool,
    ) -> list[Q] | None:
        """A field relation's arms, or an untagged polymorphic arrow flattened into its owner.

        Following the relation counts one hop, shared by all concrete types.
        Tagged expressions retain their own memo/visit boundary.
        """
        if isinstance(expr, PermArrow) and not self._tagged_inside(expr):
            relation = next((r for r in definition.relations if r.name == expr.via), None)
            if relation is None or len(relation.allowed_subjects) <= 1:
                return None
            target = expr.target
        elif isinstance(expr, Relation):
            relation = expr
        else:
            return None
        if not isinstance(relation.backing, FieldBinding):
            return None
        visits = self._follow(visits)
        key = definition.resource_type, relation.name
        resolved = self._fields.get(key)
        if resolved is None:
            try:
                resolved = self._fields[key] = _resolve_field_backing(definition, relation)
            except ValueError as exc:
                raise SchemaError(
                    f"Field backing {definition.resource_type}#{relation.name} does not resolve "
                    f"against the models (rebac.E009): {exc}"
                ) from exc
        return [
            self._field_relation(arm, at, bound, visits, target, depth_possible) for arm in resolved
        ]

    def _relation(
        self,
        definition: Definition,
        relation: Relation | _StoredUnion,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        *,
        target: str | None = None,
        depth_possible: bool,
    ) -> Q:
        parts = self._arrow_parts(
            definition, relation, at, bound, visits, target=target, depth_possible=depth_possible
        )
        if parts is not None:
            return self._union(at, parts)
        # Following a relation moves to its subjects: one hop.
        visits = self._follow(visits)
        if isinstance(relation, _StoredUnion):
            # Nonrecursive members cannot be reached from their targets. The
            # hop is shared, but no group's result enters a member's memo/visits.
            return self._stored_relation(
                definition, relation, at, bound, visits, target, depth_possible
            )
        key = definition.resource_type, relation.name
        if isinstance(relation.backing, ConstBinding):
            resolved_const = self._constants.get(key) or resolve_const_backing(definition, relation)
            if resolved_const is None:
                raise SchemaError(
                    f"Constant backing {definition.resource_type}#{relation.name} does not resolve "
                    "against the models (rebac.E009)."
                )
            self._constants[key] = resolved_const
            return self._const_relation(resolved_const, at, bound, visits, target, depth_possible)
        if isinstance(relation.backing, AttributeBinding):
            resolved_attr = self._attributes.get(key) or resolve_attribute_backing(
                definition, relation
            )
            if resolved_attr is None:
                raise SchemaError(
                    f"Attribute backing {definition.resource_type}#{relation.name} does not resolve "
                    "against the models (rebac.E009)."
                )
            self._attributes[key] = resolved_attr
            return self._attribute_relation(
                resolved_attr, relation, at, bound, visits, target, depth_possible
            )
        if isinstance(relation.backing, LineageBinding):
            if key not in self.program._lineages:
                self.program._lineages[key] = resolve_lineage_backing(definition, relation)
            resolved_lineage = self.program._lineages[key]
            if resolved_lineage is None:
                raise SchemaError(
                    f"Lineage backing {definition.resource_type}#{relation.name} does not resolve "
                    "against the models (rebac.E009)."
                )
            return self._lineage_relation(
                resolved_lineage, at, bound, visits, target, depth_possible
            )
        return self._stored_relation(
            definition, relation, at, bound, visits, target, depth_possible
        )

    def _subject_rows(
        self,
        allowed_type: str,
        name: str | None,
        model: type[models.Model],
        identity: str,
        bound: Bound,
        visits: Mapping[Key, int],
        depth_possible: bool,
    ) -> QuerySet[Any] | bool | Q:
        """The subject-model rows that admit the actor; ``True`` for every row.

        With ``name`` (an arrow target or a subject-set relation) a row admits
        the actor when the actor holds it there. Without it the actor must be
        the row.  A set decided before the statement comes back as its keys.
        ``_BOUND`` when no row does and only folded constant arms say so: the
        relation through them is then a bound of its own type (``_bounded``).
        """
        if name is None:
            if self.shape.type != allowed_type or self.shape.relation:
                return False
            direct = (model, identity)
            if direct != self.shape.identity:
                # _canonical must check this other domain against the actual
                # reader id. Its result isn't part of the operation shape.
                self._dependencies = None
            if direct not in self._subjects:
                if not self._canonical(model, identity):
                    return False
                self._subjects[direct] = model._base_manager.using(self.using).filter(
                    **{identity: self._native(model, identity)}
                )
            return self._subjects[direct]
        _, field = model_identity_fields(model, identity)
        member = self._holds(
            (allowed_type, name),
            At(allowed_type, F(identity), field, True),
            bound,
            visits,
            depth_possible=depth_possible,
        )
        if member is _FALSE:
            return False
        if member is _BOUND:
            return _BOUND
        if member is _TRUE:
            return True
        # _holds retains the predicate for its exact path, bound, point and
        # compiler state in _memo. Reuse only that very predicate, never a
        # structurally equal Q that might carry different operands.
        memo = (model, identity, id(member))
        if memo not in self._subjects:
            self._subjects[memo] = model._base_manager.using(self.using).filter(member)
        return self._subjects[memo]

    def _target_ids(
        self,
        allowed_type: str,
        name: str | None,
        model: type[models.Model],
        identity: str,
        bound: Bound,
        visits: Mapping[Key, int],
        depth_possible: bool,
    ) -> QuerySet[Any] | bool | Q:
        """The target row projection of a field arm, independent of the incoming link."""
        from ..evaluator import _counting

        if name is None:
            return self._subject_rows(
                allowed_type, name, model, identity, bound, visits, depth_possible
            )
        key = (allowed_type, name)
        _, scalar = model_identity_fields(model, identity)
        at = At(allowed_type, F(identity), scalar, True)
        predicate = self._memo_key(key, at, bound, visits, depth_possible)
        memo = model, identity, predicate
        cached = self._targets.get(memo)
        if cached is not None:
            ids, local = cached
            if self._dependencies is not None:
                if local is None:
                    self._dependencies = None
                else:
                    self._dependencies.update(local)
            return ids
        if self._covers(key, bound):
            # No target set: the field arm becomes its link's existence test.
            return True
        inline = (
            bound is Bound.LOWER
            and bool(self.witnessed)
            and (
                key in self.witnessed
                or not self.witnessed.isdisjoint(self.program.inherited_targets(key))
            )
        )
        operation = self._operation
        counts = _counting(self.using)
        full: tuple[Any, ...] = ()
        reason = ""
        if self._inline_target or inline:
            reason = "inline-target" if self._inline_target else "expanded"
        elif operation is None or not isinstance(self.now, _Param) or self.now.marker is not CLOCK:
            reason = "binding"
        else:
            full, definitions, reason = operation._definitions(self, model, identity, predicate)
            if definitions:
                # Names are content-addressed. Allocate every name here
                # before importing any part of the dependency chain. If
                # safe_name would change a reference, let Django rebuild it.
                for item in definitions:
                    if self._cte_name(id_name(item.template)) != item.name:
                        reason = "name"
                        break
                    previous = self._id_sets.get(item.name)
                    if previous is not None and previous.template != item.template:
                        reason = "name"
                        break
                    if previous is not None and not ctes._same_params(previous.params, item.params):
                        reason = "binding"
                        break
                else:
                    # Only the final column is consumed here. A dependency
                    # needed separately gets its own Django tree in _ids.
                    target = definitions[-1]
                    cte = self._id_set_names.get(target.template)
                    if cte is None:
                        column = model._base_manager.using(self.using).order_by().values(identity)
                        cte = CTE(column, name=target.name)
                        self._id_set_names[target.template] = cte
                    ids = self._cte_queryset(cte).order_by()
                    local = {d.name: self._id_sets.setdefault(d.name, d) for d in definitions}
                    if self._dependencies is not None:
                        self._dependencies.update(local)
                    self._targets[memo] = ids, local
                    if counts is not None:
                        counts._definitions["hits"] += 1
                    return ids
        if reason and counts is not None:
            counts._definitions[f"refused:{reason}"] += 1
        subjects = self._subject_rows(
            allowed_type, name, model, identity, bound, visits, depth_possible
        )
        if not isinstance(subjects, QuerySet):
            if full and not reason and counts is not None:
                counts._definitions["refused:no-definition"] += 1
            return subjects
        target_ids = subjects.order_by().values(identity)
        ids = target_ids if inline or self._inline_target else self._ids(target_ids)
        _, dependencies = self._memo[predicate]
        local = dependencies
        if ids is not target_ids and dependencies is not None:
            definition = self._id_sets[ids.query.base_table]
            local = {**dependencies, definition.name: definition}
            if full and not reason:
                assert operation is not None
                # Keep the projected definition last even if an earlier
                # operand registered the same set. Registration is idempotent.
                operation._remember(full, (*dependencies.values(), definition))
                if counts is not None:
                    counts._definitions["builds"] += 1
        elif full and not reason and counts is not None:
            counts._definitions[
                "refused:binding" if dependencies is None else "refused:no-definition"
            ] += 1
        self._targets[memo] = ids, local
        return ids

    def _field_relation(
        self,
        resolved: ResolvedFieldBacking,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        target: str | None,
        depth_possible: bool,
    ) -> Q:
        if (
            self.point is not None
            and not self._negated
            and not self.point.may_name(resolved, at, self.using)
        ):
            # The point row names another type: this arm's chain is not built.
            return _FALSE
        allowed = resolved.allowed
        if allowed.relation and not self._is_relation(allowed.type, allowed.relation):
            return _FALSE
        target_path = resolved.target_values_path()
        name = target if target is not None else (allowed.relation or None)
        subjects = self._target_ids(
            allowed.type,
            name,
            resolved.target_model,
            resolved.target_id_attr,
            bound,
            visits,
            depth_possible,
        )
        if subjects is False:
            return _FALSE
        if subjects is _BOUND:
            return self._bounded(at)
        assert not isinstance(subjects, Q)
        # Whether the predicate reads the targets' own rows; otherwise a
        # reference that nothing constrains is checked against them.
        through_rows = True
        if subjects is True:
            source_q = Q(**{f"{target_path}__isnull": False})
            through_rows = False
        elif name is None:
            source_q = Q(
                **{target_path: self._native(resolved.target_model, resolved.target_id_attr)}
            )
            through_rows = False
        else:
            source_q = Q(**{f"{target_path}__in": subjects})
        # A GenericForeignKey backing holds the rows of one content type.
        generic = resolved.generic_q(self.using, exists=not through_rows)
        source_q = Q(**resolved.filters) & generic & source_q
        # Two arms over one multi-valued path must not share its join, so
        # only a single-valued lookup may be inlined into the caller's filter.
        if at.row and resolved.single_valued:
            return source_q
        rows = resolved.source_model._base_manager.using(self.using).filter(
            Q(Coalesce(source_q, False, output_field=models.BooleanField()))
            if at.restricted
            else source_q
        )
        return self._model_membership(at, rows, resolved.source_model, resolved.source_id_attr)

    def _lineage_relation(
        self,
        resolved: ResolvedLineageBacking,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        target: str | None,
        depth_possible: bool,
    ) -> Q:
        """A row and its ancestors-or-self, without a self-referencing CTE.

        Lists use holders and indexed subtrees. A literal point constrains
        every union arm before id-set sharing, so the below arms cannot
        enumerate the holders' whole subtrees.
        """
        model, identity = resolved.model, resolved.identity
        subjects = self._subject_rows(
            resolved.resource_type, target, model, identity, bound, visits, depth_possible
        )
        if subjects is False:
            return _FALSE
        if subjects is _BOUND:
            return self._bounded(at)
        assert not isinstance(subjects, Q)
        rows = model._base_manager.using(self.using)
        if subjects is True:
            # Every row admits the actor, and every row is in its own lineage.
            return _TRUE if at.row else self._model_membership(at, rows.all(), model, identity)
        holder_ids = self._ids(subjects.order_by().values(identity))
        holders = rows.filter(**{f"{identity}__in": holder_ids})
        below = resolved.below(holders, name=self._cte_name("rebac_holders"))
        if _one_object(at.ref):
            candidate = (
                identity_codec(model, identity).to_column(cast(Expression, at.ref))
                if at.key is None
                else at.ref
            )
            below = [each.filter(**{identity: candidate}) for each in below]
            holder_ids = self._ids(holders.filter(**{identity: candidate}).values(identity))
        # The id sets hold identities already: their union is the relation's,
        # with no second pass through the model's rows.
        sets = [holder_ids, *(self._ids(each) for each in below)]
        members = sets[0].union(*sets[1:])
        if at.row:
            return self._in(at.ref, members)
        return self._model_membership(
            at, rows.filter(**{f"{identity}__in": self._ids(members)}), model, identity
        )

    def _fixed_rows(self, target_q: Q) -> QuerySet[Any]:
        # A fixed target is a Boolean question of no outer row. Reuse
        # an EXISTS body's own constant projection where possible;
        # a compound predicate uses the already-required policy singleton.
        # schema.sources imports this package during app loading; a
        # top-level model import would precede Django's ready registry.
        from ..models.generation import SchemaGeneration

        child = target_q.children[0] if len(target_q.children) == 1 else None
        singleton: QuerySet[Any]
        if not target_q.negated and isinstance(child, Exists):
            singleton = QuerySet(model=child.query.model, query=child.query, using=self.using)
        else:
            singleton = (
                SchemaGeneration.objects.using(self.using)
                .filter(pk=1)
                .filter(target_q)
                .values("pk")
            )
        return singleton

    def _pinned_absence(
        self, resolved: ResolvedConstBacking, at: At, bound: Bound, target: str | None
    ) -> Q | None:
        if (
            target is not None
            and bound is Bound.LOWER
            and not self._converging
            and (self._negated == 0 or self.even_exclusion_facts)
            and self.answers.get((resolved.target_resource_type, target, resolved.target_id))
            is False
        ):
            # This whole arrow is absent, including a filtered occurrence.
            # Preserve the id set's planning size without exploring the target
            # or requiring an actor profile; one-object predicates size no set.
            return self._bounded(at) if connections[self.using].vendor == "postgresql" else _FALSE
        return None

    def _const_relation(
        self,
        resolved: ResolvedConstBacking,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        target: str | None,
        depth_possible: bool,
    ) -> Q:
        allowed = resolved.relation.allowed_subjects[0]
        if allowed.relation and not self._is_relation(allowed.type, allowed.relation):
            return _FALSE
        absent = self._pinned_absence(resolved, at, bound, target)
        if absent is not None:
            return absent
        if target is not None or allowed.relation:
            name = target if target is not None else allowed.relation
            target_key = (allowed.type, name)
            fixed = At(allowed.type, Value(resolved.target_id), None, False)
            target_q = self._holds(target_key, fixed, bound, visits, depth_possible=depth_possible)
            if (
                connections[self.using].vendor == "postgresql"
                and self.actor_identity is None
                and target_key not in self.program.recursive
                and target_key not in self.program.alias_cycles
                and all(target_q is not q for q in (_TRUE, _FALSE, _BOUND))
            ):
                target_q = Q(Exists(self._ids(self._fixed_rows(target_q))))
            if target_q is _FALSE and self._left_out(
                target_key, fixed, at, bound, visits, depth_possible
            ):
                target_q = _BOUND
        else:
            target_q = _truth(
                self.shape.type == allowed.type
                and self.shape.named_id == resolved.target_id
                and not self.shape.relation
            )
        if not resolved.filters or target_q is _FALSE:
            return target_q
        local_q = Q(**resolved.filters)
        if at.row:
            return _and(local_q, target_q)
        rows = resolved.source_model._base_manager.using(self.using).filter(local_q)
        return _and(
            self._model_membership(at, rows, resolved.source_model, resolved.source_id_attr),
            target_q,
        )

    def _bounded(self, at: At) -> Q:
        """What a relation is whose every subject is ruled out by folded constant arms alone.

        Its own bound: the full statement could admit every row here through
        it, and one bound says so without a subquery that selects nothing. A
        check of one object sizes no id set, and carries none.
        """
        return _FALSE if _one_object(at.ref) else _BOUND

    def _left_out(
        self,
        key: Key,
        fixed: At,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        depth_possible: bool,
    ) -> bool:
        """Whether a constant arm that sizes an id set is false by the profile alone.

        The full statement plans every id set of the arm's type as large as the
        type, because the arm may admit every row. Without the arm PostgreSQL
        trusts its estimate of the actor's own rows, and where that is low it
        scans the id set once for each row of a statement that embeds the scope
        twice (``_PlannerBound``). A check of one object sizes no id set.
        """
        if (
            self.profile is None
            or _one_object(at.ref)
            or (
                self._negated
                and not (
                    self.even_exclusion_facts and bound is Bound.LOWER and not self._converging
                )
            )
        ):
            return False
        if connections[self.using].vendor != "postgresql":
            return False
        if self._unprofiled is None:
            # Its exploratory id sets must not become this statement's definitions.
            self._unprofiled = Compiler(
                self.schema,
                self.actor,
                self.using,
                tagged=self.tagged,
                verdicts=self.verdicts,
                now=self.now,
                depth_limit=self.depth_limit,
                program=self.program,
                operation=self._operation,
                parametric=self.parametric,
                constraint=self._wildcard_constraint,
            )
        full = self._unprofiled._holds(key, fixed, bound, visits, depth_possible=depth_possible)
        return full is not _FALSE

    def _attribute_relation(
        self,
        resolved: ResolvedAttributeBacking,
        relation: Relation,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        target: str | None,
        depth_possible: bool,
    ) -> Q:
        allowed = relation.allowed_subjects[0]
        if allowed.relation and not self._is_relation(allowed.type, allowed.relation):
            return _FALSE
        name = target if target is not None else (allowed.relation or None)
        found = self._subject_rows(
            allowed.type,
            name,
            resolved.target_model,
            resolved.target_id_attr,
            bound,
            visits,
            depth_possible,
        )
        if found is False:
            return _FALSE
        if found is _BOUND:
            return self._bounded(at)
        assert not isinstance(found, Q)
        every = resolved.target_model._base_manager.using(self.using)
        subjects = (every if found is True else found).filter(Q(**resolved.filters))
        if resolved.resource is not None:
            subjects = subjects.filter(resolved.value_filter(resolved.value))
            derived = self._wire_equal(at, resolved.resource) & Q(Exists(subjects))
            fallback = ~self._wire_equal(at, resolved.resource)
            definition = self.schema.get_definition(at.resource_type)
            assert definition is not None
            return self._union(
                at,
                [
                    derived,
                    _and(
                        fallback,
                        self._stored_relation(
                            definition, relation, at, bound, visits, target, depth_possible
                        ),
                    ),
                ],
            )
        field = resolved.field
        if isinstance(field, (models.CharField, models.TextField)):
            values = subjects.exclude(**{field.name: ""}).exclude(**{f"{field.name}__isnull": True})
            return self._in(at.ref, values.order_by().values(field.name))
        present = subjects.exclude(**{f"{field.name}__isnull": True}).order_by().values(field.name)
        # Convert the wire identity, not the indexed model column.
        if at.key is None:
            converted = identity_codec(resolved.target_model, field.name).to_column(
                cast(Expression, at.ref)
            )
            return self._in(converted, present)
        return self._in(at.ref, present)

    def _stored_relation(
        self,
        definition: Definition,
        relation: Relation | _StoredUnion,
        at: At,
        bound: Bound,
        visits: Mapping[Key, int],
        target: str | None,
        depth_possible: bool,
        only: Sequence[AllowedSubject] | None = None,
    ) -> Q:
        def follow(key: Key, subject: At) -> Q:
            return self._holds(key, subject, bound, visits, depth_possible=depth_possible)

        return self._named_membership(
            self._stored_shape(definition, relation, at, bound, target, follow, only)
        )

    def _stored_shape(
        self,
        definition: Definition,
        relation: Relation | _StoredUnion,
        at: At,
        bound: Bound,
        target: str | None,
        follow: Callable[[Key, At], Q],
        only: Sequence[AllowedSubject] | None = None,
    ) -> _StoredShape | Q:
        """Resolve sets and arrows at their wire subject through the caller's traversal.

        A constant or point already has its answer. Only a row lookup needs an
        emitter to choose how to project and reference its identity rows.
        """
        if isinstance(relation, _StoredUnion):
            condition = Q(
                resource_type=definition.resource_type,
                relation__in=tuple(item.name for item in relation.relations),
            )
            allowed_subjects = relation.allowed_subjects
        else:
            condition = Q(resource_type=definition.resource_type, relation=relation.name)
            allowed_subjects = self._profile_subjects(definition, relation, bound, target, only)
        # Several allowed subjects can share one membership test: an arrow
        # looks only at the subject's type, a subject set at its type and
        # relation.  Each test is compiled once and joined with all its shapes,
        # so a recursive arrow stays one reference per level.
        # Caveat alternatives on the same subject shape share their metadata
        # predicates too. Repeating scalar registry lookups for each caveat
        # otherwise makes an ordinary 50-item bulk probe exceed its SQL budget.
        alternatives: dict[AllowedSubject, set[str]] = {}
        for allowed in allowed_subjects:
            shape_key = replace(allowed, with_caveat="")
            alternatives.setdefault(shape_key, set()).add(allowed.with_caveat)
        shapes: dict[tuple[str, str, str], Q] = {}
        for allowed in allowed_subjects:
            caveats = alternatives.pop(replace(allowed, with_caveat=""), None)
            if caveats is None:
                continue
            if allowed.relation and not self._is_relation(allowed.type, allowed.relation):
                continue
            names = sorted(caveats)
            shape = Q(
                subject_type=allowed.type,
                subject_relation=allowed.relation,
                **({"caveat_name": names[0]} if len(names) == 1 else {"caveat_name__in": names}),
            )
            if allowed.wildcard:
                shape &= Q(subject_id="*")
            else:
                shape &= ~Q(subject_id="*")
                if allowed.id:
                    shape &= Q(subject_id=allowed.id)
            if target is not None:
                group = ("arrow", allowed.type, "")
            elif allowed.relation:
                group = ("set", allowed.type, allowed.relation)
            elif allowed.wildcard:
                group = ("wildcard", allowed.type, "")
            else:
                group = ("subject", allowed.type, allowed.id)
            shapes[group] = _or(shapes.get(group, _FALSE), shape)
        admitted = _FALSE
        # Tests that nest a subquery go last (see ``_tuple_identity_rows``).
        order = {"subject": 0, "wildcard": 1, "set": 2, "arrow": 3}
        for (kind, allowed_type, detail), shape in sorted(
            shapes.items(), key=lambda item: (order[item[0][0]], item[0][1], item[0][2])
        ):
            subject_at = At(allowed_type, F("subject_id"), None, False)
            if kind == "arrow":
                assert target is not None
                member = follow((allowed_type, target), subject_at)
            elif kind == "set":
                member = follow((allowed_type, detail), subject_at)
            elif kind == "wildcard":
                member = _truth(
                    self.shape.type == allowed_type
                    and (
                        (self._wildcard_constraint and self.subject_set_constraints)
                        or not self.shape.relation
                    )
                )
            else:
                member = _and(
                    _truth(
                        self.shape.type == allowed_type
                        and (not detail or self.shape.named_id == detail)
                        and not self.shape.relation
                    ),
                    Q(subject_id=self._wire()),
                )
            admitted = _or(admitted, _and(shape, member))
        if admitted is _FALSE:
            return _FALSE
        if admitted is _BOUND:
            return self._bounded(at)
        return self._tuple_shape(
            at, condition, admitted, live=self._live_q(relation.with_expiration, bound)
        )

    def _profile_subjects(
        self,
        definition: Definition,
        relation: Relation,
        bound: Bound,
        target: str | None,
        only: Sequence[AllowedSubject] | None = None,
    ) -> tuple[AllowedSubject, ...]:
        """Apply the existing per-relation absence rule before SQL grouping."""
        subjects = relation.allowed_subjects if only is None else tuple(only)
        # An arrow never uses the direct-membership profile. The unnegated
        # branch also serves non-authorizing UPPER point roots; only the
        # additional uses need the convergence guard.
        absent = (
            target is None
            and self.profile is not None
            and (
                not self._negated
                or (self.even_exclusion_facts and bound is Bound.LOWER and not self._converging)
            )
            and (definition.resource_type, relation.name) not in self.profile
            and (PROFILE_ANY, relation.name) not in self.profile
        )
        if not absent:
            return subjects
        return tuple(
            allowed
            for allowed in subjects
            if allowed.wildcard
            or (allowed.relation and not self._decidable_set((allowed.type, allowed.relation)))
        )

    def _decidable_set(self, key: Key, seen: frozenset[Key] = frozenset()) -> bool:
        """Whether membership of a subject set is read from relationship rows alone.

        The profile follows stored subject sets only: a set whose relation is
        backed, or that admits a set which is, may hold the actor without a row
        the profile reads, so an arm through it is always compiled.
        """
        found = self._decidable_sets.get(key)
        if found is not None:
            return found
        if key in seen:
            return True
        definition = self.schema.get_definition(key[0])
        relation = next(
            (item for item in definition.relations if item.name == key[1])
            if definition
            else iter(()),
            None,
        )
        decidable = relation is not None and relation.backing is None
        if decidable:
            assert relation is not None
            decidable = all(
                not allowed.relation
                or self._decidable_set((allowed.type, allowed.relation), seen | {key})
                for allowed in relation.allowed_subjects
            )
        if not seen:
            self._decidable_sets[key] = decidable
        return decidable

    def _is_relation(self, type_: str, name: str) -> bool:
        definition = self.schema.get_definition(type_)
        return definition is not None and any(r.name == name for r in definition.relations)

    # ---------- Identity ----------

    def _tuple_membership(
        self, at: At, rows: QuerySet[Any] | Q, last: Q | None = None, *, live: Q | None = None
    ) -> Q:
        return self._named_membership(self._tuple_shape(at, rows, last, live=live))

    def _tuple_shape(
        self, at: At, rows: QuerySet[Any] | Q, last: Q | None = None, *, live: Q | None = None
    ) -> _StoredShape | Q:
        point = at.key is None and _one_object(at.ref)
        if point:
            # A point must supply its positive type condition, not already
            # compiled rows whose endpoint restriction we cannot establish.
            assert isinstance(rows, Q), "Point membership requires an uncompiled condition"
            assert (
                not rows.negated
                and rows.connector == Q.AND
                and ("resource_type", at.resource_type) in rows.children
            ), "Point membership requires its resource type as a positive conjunct"
            rows &= Q(resource_id=at.ref)
        selected: QuerySet[Any] = self._tuples(rows) if isinstance(rows, Q) else rows
        if live is not None:
            selected = selected.filter(live)
        if point:
            return Q(Exists(selected.filter(last) if last is not None else selected))
        return _StoredShape(at, selected, last)

    def _named_membership(self, shape: _StoredShape | Q, *, inline_guard: bool = False) -> Q:
        if isinstance(shape, Q):
            return shape
        ids, converted = self._tuple_identity_rows(shape.at, shape.rows, shape.last)
        if inline_guard:
            # This projection is only consumed positively inside the keys
            # WHERE. Neither a null link nor a failed conversion can match.
            # The surrounding scope, not this IN, may be negated by a caller.
            if ids.query.selected and "_rebac_native_id" in ids.query.selected:
                ids = ids.values(_key=F("_rebac_native_id"))
            named = self._ids(ids, materialized=shape.at.candidates and converted)
            return Q(In(shape.at.ref, named))
        return self._in(
            shape.at.ref, ids, materialized=shape.at.candidates and converted, converted=converted
        )

    def _inline_membership(self, shape: _StoredShape | Q, *, reuse: bool = False) -> Q:
        """A nested lookup, including any identity bridge, registering no new set."""
        if isinstance(shape, Q):
            return shape
        ids, converted = self._project_identity(shape.at, shape.rows, shape.last, named=False)
        if reuse:
            # An accepted target can already define this exact projection.
            # Compare the full signature, including its operands, never a
            # permission name or a predicate from another compiler.
            ids = self._ids(ids, existing_only=True)
        ref = shape.at.ref
        if converted:
            return self._inline_match(shape.at, ids)
        return self._membership(ref, ids, materialized=False, converted=False)

    def _inline_match(self, at: At, ids: QuerySet[Any]) -> Q:
        """Two-valued membership in a projection of native identities."""
        ref = at.ref
        if at.key is None:
            # A tuple names a row whose columns carry the next edge.
            model = model_for_resource_type(at.resource_type)
            assert model is not None
            ref = identity_codec(model).to_column(cast(Expression, ref))
        # Filtering the projected annotation for NULL would repeat the
        # entire conversion. IN can be true only for a non-null reference.
        # Both false and unknown leave the CASE null, even under negation.
        match = models.Case(models.When(In(ref, ids), then=at.ref))
        return Q(IsNull(match, False))

    def _tuple_identity_rows(
        self, at: At, rows: QuerySet[Any], last: Q | None = None
    ) -> tuple[QuerySet[Any], bool]:
        return self._project_identity(at, rows, last, named=True)

    def _project_identity(
        self, at: At, rows: QuerySet[Any], last: Q | None, *, named: bool
    ) -> tuple[QuerySet[Any], bool]:
        """The resource ids in ``at``'s domain, and whether conversion was needed.

        ``last`` is applied after every other condition.  SQLite measures an
        expression's depth through its subqueries, and a chain of ANDs is
        left-deep, so a nested subquery must be the final conjunct.
        """
        model = model_for_resource_type(at.resource_type)
        identity = resource_id_attr(model) if model is not None else None
        if model is None:
            subject_model = model_for_subject_type(at.resource_type)
            if subject_model is not None:
                model, identity = subject_model
        if at.key is None or model is None:
            if last is not None:
                rows = rows.filter(last)
            return rows.order_by().values("resource_id"), False
        assert identity is not None
        _, identity_field = model_identity_fields(model, identity)
        converted = rows.annotate(
            _rebac_native_id=identity_codec(model, identity).to_column("resource_id")
        )
        if last is not None:
            converted = converted.filter(last)
        native = converted.order_by().values("_rebac_native_id")
        if at.key is identity_field:
            return cast(QuerySet[Any], native), True
        bridge = model._base_manager.using(self.using).filter(
            **{f"{identity}__in": self._ids(native) if named else native}
        )
        return cast(QuerySet[Any], bridge.order_by().values(at.key.name)), True

    def point_witness(self, at: At) -> Q:
        """The point row still has the content types its arms were chosen by."""
        point = self.point
        if point is None or at.ref is not point.ref:
            return _TRUE
        model = model_for_resource_type(at.resource_type)
        if model is None:
            return _TRUE
        rows = model._base_manager.using(self.using).filter(**dict(point.types))
        return self._model_membership(at, rows, model, resource_id_attr(model))

    def _model_membership(
        self,
        at: At,
        rows: QuerySet[Any],
        model: type[models.Model],
        identity: str,
    ) -> Q:
        native = rows.order_by().values(identity)
        if at.key is None:
            # The model column remains native. Convert a wire reference when
            # the identity originates in a tuple or a constant.
            converted = identity_codec(model, identity).to_column(cast(Expression, at.ref))
            if _one_object(at.ref):
                # One object: look its row up by key instead of building the set.
                return Q(Exists(rows.order_by().filter(**{identity: converted})))
            return self._in(converted, native)
        _, canonical = model_identity_fields(model, identity)
        if at.key is canonical:
            if at.restricted:
                # The root row is already restricted. Keep multi-valued arms
                # separate, but probe this source identity instead of enumerating
                # every readable source row before matching the candidate.
                return Q(Exists(rows.filter(Exact(F(identity), _one_level_out(at.ref)))))
            return self._in(at.ref, native)
        bridge = model._base_manager.using(self.using).filter(
            **{f"{identity}__in": self._ids(native)}
        )
        return self._in(at.ref, bridge.order_by().values(at.key.name))

    def _wire_equal(self, at: At, wire_id: str | Expression) -> Q:
        wire = (
            Value(wire_id, output_field=models.TextField()) if isinstance(wire_id, str) else wire_id
        )
        if at.key is None:
            return _and(_not_null(at.ref), Q(Exact(at.ref, wire)))
        model = model_for_resource_type(at.resource_type)
        if model is None:
            return _FALSE
        _, canonical = model_identity_fields(model, resource_id_attr(model))
        if at.key is canonical:
            return Q(Exact(at.ref, identity_codec(model).to_column(wire)))
        target = (
            model._base_manager.using(self.using)
            .filter(**{resource_id_attr(model): identity_codec(model).to_column(wire)})
            .order_by()
            .values(at.key.name)
        )
        return self._in(at.ref, target)
