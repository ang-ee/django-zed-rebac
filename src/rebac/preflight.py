"""Permission preflight against not-yet-persisted resources.

Auto-CRUD create mutations need to authorise a row *before* it exists.
The permission expression on the resource type may reference relations
that the new row would have once created — e.g.::

    definition blog/post {
        relation vault: blog/vault
        permission create = vault->write
    }

There are no ``Relationship`` rows on ``blog/post:<id>`` yet, so the
normal :meth:`LocalBackend.check_access` short-circuits to deny. Instead,
the caller supplies the relations the row *would* carry, and
:func:`check_new` evaluates the permission expression against that
in-memory overlay using the shared
:func:`rebac.schema.walker.eval_expr` walker. Arrow hops cross into
the (real) target resources via :meth:`LocalBackend.check_access` — so all
post-hop evaluation reuses the canonical backend semantics; only the
top-level lookups are virtual.

The walker is tri-state, so caveat-conditional results on real arrow
targets propagate cleanly:

* ``CheckResult.conditional(missing=...)`` on a hop's target is
  surfaced through the AST and emerges as a top-level
  ``CONDITIONAL_PERMISSION`` with the union of missing parameter
  names, matching SpiceDB's contract.

Limitations (v0.4):

* Caveats on the **top-level virtual tuples** are not supported — known
  relations in the ``relationships`` overlay are ``SubjectRef`` sequences with no
  caveat name or pinned context. These tuples must match an explicitly
  uncaveated schema alternative; required-caveat alternatives fail closed.
  Caveat-conditional ``create`` permissions remain
  evaluated through :meth:`LocalBackend.check_access` for the *post-hop*
  targets only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from .conf import app_settings
from .errors import PermissionDepthExceeded, SchemaError
from .schema.ast import ConstBinding, FieldBinding, LineageBinding, PermRef
from .schema.cache import schema_operation
from .schema.introspection import permission_sources, relation_dependencies
from .schema.walker import (
    WalkContext,
    _UnknownRelation,
    eval_expr,
    find_permission,
    find_relation,
    subject_allowed_by_relation,
)
from .types import CheckResult, ObjectRef, PermissionResult, SubjectRef

if TYPE_CHECKING:  # pragma: no cover
    from .backends.local import LocalBackend
    from .schema.ast import Definition, Schema


@schema_operation
def _check_new_model(
    instance: Any,
    *,
    subject: SubjectRef,
    using: str | None = None,
    backend: LocalBackend | None = None,
    context: dict[str, object] | None = None,
) -> CheckResult:
    """Evaluate one constructed Django candidate through :func:`check_new`."""

    from .actors import to_subject_ref
    from .backends import backend as _current_backend
    from .field_backing import proposed_forward_relationships
    from .resources import model_resource_type

    if not app_settings.REBAC_ENABLED:
        return CheckResult.has(reason="permissions are not enforced")
    active_backend = backend if backend is not None else _current_backend()
    resource_type = model_resource_type(type(instance))
    if resource_type is None:
        return CheckResult.has()
    schema = active_backend.schema()
    definition = schema.get_definition(resource_type)
    relationships: dict[str, tuple[SubjectRef, ...] | None] = {}
    if definition is not None:
        required_relations = _candidate_relations(schema, resource_type, "create")
        relationships = proposed_forward_relationships(
            instance,
            definition,
            required_relations=required_relations,
            using=using,
        )
        proposed = instance.proposed_relationships(using=using)
        for name in sorted(proposed):
            relation = find_relation(definition, name)
            if relation is None:
                raise SchemaError(
                    f"{resource_type}#{name} is not a declared relation; "
                    "proposed_relationships() must name schema relations"
                )
            if isinstance(relation.backing, (FieldBinding, ConstBinding, LineageBinding)):
                backing_kind = (
                    "field"
                    if isinstance(relation.backing, FieldBinding)
                    else "lineage"
                    if isinstance(relation.backing, LineageBinding)
                    else "const"
                )
                raise SchemaError(
                    f"{resource_type}#{name} is {backing_kind}-backed; "
                    "proposed_relationships() must not supply library-owned relations"
                )
            if name not in required_relations:
                continue
            relationships[name] = tuple(to_subject_ref(candidate) for candidate in proposed[name])
    # The candidate's stored parents are asked about on the alias it would be
    # written to; check_new() itself names no alias.
    token = _candidate_alias.set(using)
    try:
        return check_new(
            subject=subject,
            action="create",
            resource_type=resource_type,
            relationships=relationships,
            backend=active_backend,
            context=context,
        )
    finally:
        _candidate_alias.reset(token)


# The alias a model candidate would be written to, while the create gate asks
# check_new() about it: the stored rows its relations reach are asked about
# there. A direct call names no alias, and they are asked about where the
# backend routes a point check.
_candidate_alias: ContextVar[str | None] = ContextVar("rebac_candidate_alias", default=None)

# The new row doesn't exist yet — eval_expr threads a resource_id through
# its dispatcher but the preflight callbacks never query it (relations are
# virtual; arrows route through the backend on the real target's id).
_VIRTUAL_RESOURCE_ID = ""


@schema_operation
def check_new(
    *,
    subject: SubjectRef,
    action: str,
    resource_type: str,
    relationships: Mapping[str, Sequence[SubjectRef] | None] | None = None,
    backend: LocalBackend | None = None,
    context: dict[str, object] | None = None,
) -> CheckResult:
    """Check whether ``subject`` may perform ``action`` on a not-yet-persisted
    resource of ``resource_type``, given the relations it would carry.

    ``relationships`` maps relation name → the subjects the new row would
    point at via that relation. Empty / missing relation names are treated
    as "no row" — exactly the persisted semantics. A ``None`` value marks a
    relation whose subjects cannot be resolved before insertion. Any arm
    referencing that relation denies, including through intersections,
    exclusions, arrows, or sub-permissions; an independently granted union
    arm can still authorize the action. This is distinct from a caveat's
    conditional result and does not produce ``CONDITIONAL_PERMISSION``.

    Returns a three-state :class:`CheckResult`:

    * ``HAS_PERMISSION`` — every required path resolved True.
    * ``NO_PERMISSION`` — every path resolved False (or the row carries
      no qualifying relations / built-in actor terms).
    * ``CONDITIONAL_PERMISSION`` — at least one path (typically an arrow
      hop into a caveat-bound real row) is conditional on caveat
      parameters not yet supplied. ``conditional_on`` carries the union
      of missing parameter names.

    ``action`` may name either a declared permission or — for direct
    membership checks — a declared relation. An unknown name yields a
    diagnostic ``NO_PERMISSION``.
    """
    if not app_settings.REBAC_ENABLED:
        return CheckResult.has(reason="permissions are not enforced")
    from .backends import backend as _current_backend

    rels: Mapping[str, Sequence[SubjectRef] | None] = relationships or {}
    active_backend = backend if backend is not None else _current_backend()

    schema = active_backend.schema()

    definition = schema.get_definition(resource_type)
    if definition is None:
        return CheckResult.no(reason=f"unknown resource type: {resource_type}")

    permission = find_permission(definition, action)
    relation = find_relation(definition, action)
    if permission is None and relation is None:
        return CheckResult.no(reason=f"unknown action: {resource_type}#{action}")

    from .codec import identity_codec
    from .resources import model_for_subject_type, model_resource_type

    for name, candidates in rels.items():
        declared = find_relation(definition, name)
        if declared is None:
            return CheckResult.no(reason=f"unknown proposed relation: {name}")
        # Schema-owned constants keep their declared wire spelling, so only the
        # canonical-identity check is skipped for them; a caller-supplied
        # candidate must still be a subject the relation allows, and it can
        # only ever be the constant's own target.
        backing = declared.backing
        if isinstance(backing, ConstBinding) and not backing.filters:
            # An unfiltered constant is wholly schema-owned; a caller-supplied
            # tuple for it is a programming error that the merge below raises.
            continue
        for candidate in candidates or ():
            if not candidate.subject_id or not subject_allowed_by_relation(
                declared, candidate, caveat_name=""
            ):
                return CheckResult.no(reason=f"invalid candidate for relation: {name}")
            if isinstance(backing, ConstBinding):
                if candidate.subject_id != backing.target_id:
                    return CheckResult.no(reason=f"invalid candidate for relation: {name}")
                continue
            if candidate.subject_id == "*" and not candidate.optional_relation:
                continue
            mapped = model_for_subject_type(candidate.subject_type)
            if mapped is None:
                continue
            model, attr = mapped
            if model_resource_type(model):
                from ._id import resource_id_attr

                attr = resource_id_attr(model)
            if not identity_codec(model, attr).is_canonical(candidate.subject_id):
                return CheckResult.no(reason="non-canonical candidate subject identity")

    rels = _merge_const_backed_relationships(definition, rels)
    required_relations = _candidate_relations(schema, resource_type, action)

    missing: set[str] = set()
    ctx = _build_ctx(
        backend=active_backend,
        using=_candidate_alias.get(),
        schema=schema,
        subject=subject,
        context=context,
        missing=missing,
        relationships=rels,
        has_unknown_relations=any(rels.get(name, ()) is None for name in required_relations),
    )

    try:
        if permission is not None:
            verdict = eval_expr(
                permission.expression,
                definition=definition,
                resource_id=_VIRTUAL_RESOURCE_ID,
                depth=0,
                ctx=ctx,
            )
        else:
            # Direct-relation fallback shares the walker's relation callback.
            verdict = ctx.resolve_relation(ctx, definition, _VIRTUAL_RESOURCE_ID, action, 0, False)
    except _UnknownRelation as exc:
        return CheckResult.no(reason=f"unknown proposed relation: {exc}")

    if verdict is True:
        return CheckResult.has()
    if verdict is None:
        return CheckResult.conditional(missing=tuple(sorted(missing)))
    return CheckResult.no()


def _candidate_relations(schema: Schema, resource_type: str, action: str) -> frozenset[str]:
    """The candidate's own relations ``action`` reads, through lineage arrows too.

    An arrow over a lineage relation evaluates its target on the candidate
    itself (the row is in its own lineage), so the relations that target reads
    are the candidate's as well.
    """
    definition = schema.get_definition(resource_type)
    lineages = (
        {r.name for r in definition.relations if isinstance(r.backing, LineageBinding)}
        if definition is not None
        else set()
    )
    found: set[str] = set()
    pending = [action]
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        found |= relation_dependencies(schema, resource_type, name)
        for via, target in permission_sources(schema, resource_type, name).arrows:
            if via in lineages:
                pending.append(target)
    return frozenset(found)


def _merge_const_backed_relationships(
    definition: Definition,
    relationships: Mapping[str, Sequence[SubjectRef] | None],
) -> Mapping[str, Sequence[SubjectRef] | None]:
    """Inject schema-owned const relation subjects into the virtual overlay."""
    merged: dict[str, tuple[SubjectRef, ...] | None] = {
        name: tuple(subjects) if subjects is not None else None
        for name, subjects in relationships.items()
    }
    for relation in definition.relations:
        backing = relation.backing
        if not isinstance(backing, ConstBinding):
            continue
        if backing.filters:
            # A missing projection is unknown, not an empty edge set.
            merged.setdefault(relation.name, None)
            continue
        supplied = merged.get(relation.name, ())
        if supplied is None or supplied:
            raise SchemaError(
                f"{definition.resource_type}#{relation.name} is const-backed; "
                "check_new callers must not supply virtual tuples for synthetic relations"
            )
        if len(relation.allowed_subjects) != 1:
            continue
        allowed = relation.allowed_subjects[0]
        merged[relation.name] = (SubjectRef.of(allowed.type, backing.target_id),)
    return merged


def _stored_row_check(
    backend: LocalBackend, using: str | None, *, constraint: bool, **question: Any
) -> CheckResult:
    """A point check about a stored row the candidate reaches, on the write's alias if named."""
    if constraint:
        # This is a required/excluded operand, not a new granting question.
        # Keep it out of the ordinary point-check cache and row-scope shortcut.
        return backend._decide_on(
            using if using is not None else backend._check_alias(), constraint=True, **question
        )
    if using is None:
        return backend.check_access(**question)
    return backend._check_on(using, **question)


def _build_ctx(
    *,
    backend: LocalBackend,
    using: str | None,
    schema: Schema,
    subject: SubjectRef,
    context: dict[str, object] | None,
    missing: set[str],
    relationships: Mapping[str, Sequence[SubjectRef] | None],
    has_unknown_relations: bool,
) -> WalkContext:
    """Construct a :class:`WalkContext` whose callbacks resolve against the
    caller-supplied virtual relationships and the active backend.

    The closures capture ``relationships`` and ``backend`` so the walker
    doesn't have to know about either.
    """

    def resolve_relation(
        ctx: WalkContext,
        definition: Definition,
        resource_id: str,
        relation: str,
        depth: int,
        constraint: bool,
    ) -> bool | None:
        del resource_id  # virtual — relation lookup is dict-only
        relation_def = find_relation(definition, relation)
        if relation_def is None:
            return False
        proposed = relationships.get(relation, ())
        if proposed is None:
            raise _UnknownRelation(relation)
        candidates = list(proposed)
        return _virtual_membership(
            ctx=ctx,
            backend=backend,
            using=using,
            candidates=candidates,
            depth=depth,
            constraint=constraint,
        )

    def resolve_arrow(
        ctx: WalkContext,
        definition: Definition,
        resource_id: str,
        via: str,
        target: str,
        depth: int,
        constraint: bool,
    ) -> bool | None:
        del resource_id  # virtual — arrow walks the dict, not rows
        via_relation = find_relation(definition, via)
        if via_relation is None:
            return False
        proposed = relationships.get(via, ())
        if proposed is None:
            raise _UnknownRelation(via)
        candidates = list(proposed)
        lineage = isinstance(via_relation.backing, LineageBinding)
        if not candidates and not lineage:
            return False
        # Each arrow hop is a dispatch into another (real) resource, so
        # increments the proposed-object walk depth before its persisted lookup.
        new_depth = depth + 1
        if new_depth > ctx.depth_limit:
            raise PermissionDepthExceeded(f"Depth limit {ctx.depth_limit} exceeded")
        saw_conditional = False
        for target_subject in candidates:
            result = _stored_row_check(
                backend,
                using,
                constraint=constraint,
                subject=ctx.subject,
                action=target,
                resource=ObjectRef(target_subject.subject_type, target_subject.subject_id),
                context=ctx.context,
            )
            if result.result is PermissionResult.HAS_PERMISSION:
                return True
            if result.result is PermissionResult.CONDITIONAL_PERMISSION:
                ctx.missing.update(result.conditional_on)
                saw_conditional = True
        if lineage:
            # The candidate is in its own lineage: its target is read from the
            # candidate's relations, as the stored rows' through the backend.
            own = eval_expr(
                PermRef(target),
                definition=definition,
                resource_id=_VIRTUAL_RESOURCE_ID,
                depth=new_depth,
                ctx=ctx,
            )
            if own is True:
                return True
            if own is None:
                saw_conditional = True
        if saw_conditional:
            return None
        return False

    return WalkContext(
        schema=schema,
        subject=subject,
        context=context,
        missing=missing,
        depth_limit=app_settings.REBAC_DEPTH_LIMIT,
        resolve_relation=resolve_relation,
        resolve_arrow=resolve_arrow,
        has_unknown_relations=has_unknown_relations,
    )


def _virtual_membership(
    *,
    ctx: WalkContext,
    backend: LocalBackend,
    using: str | None,
    candidates: Sequence[SubjectRef],
    depth: int,
    constraint: bool,
) -> bool | None:
    """Tri-state membership lookup against a virtual list of subjects.

    A candidate matches when:

    * it equals the actor exactly, or
    * it is a ``<type>:*`` wildcard for the actor's type (only valid for
      direct actors in granting positions, or also qualified actors in
      required/excluded positions), or
    * it is a subject-set ref like ``auth/group:eng#member`` and the
      actor has ``member`` on ``auth/group:eng`` per the active backend.

    The subject-set hop costs one dispatch level. Anything beyond the
    depth limit raises :class:`PermissionDepthExceeded`.
    """
    saw_conditional = False
    for candidate in candidates:
        verdict = _candidate_matches(
            ctx=ctx,
            backend=backend,
            using=using,
            candidate=candidate,
            depth=depth,
            constraint=constraint,
        )
        if verdict is True:
            return True
        if verdict is None:
            saw_conditional = True
    if saw_conditional:
        return None
    return False


def _candidate_matches(
    *,
    ctx: WalkContext,
    backend: LocalBackend,
    using: str | None,
    candidate: SubjectRef,
    depth: int,
    constraint: bool,
) -> bool | None:
    subject = ctx.subject
    if (
        candidate.subject_type == subject.subject_type
        and candidate.subject_id == subject.subject_id
        and candidate.optional_relation == subject.optional_relation
    ):
        return True
    if (
        (constraint or not subject.optional_relation)
        and not candidate.optional_relation
        and candidate.subject_type == subject.subject_type
        and candidate.subject_id == "*"
    ):
        return True
    if not candidate.optional_relation:
        return False
    # Subject-set candidate: walk via the backend on the (real) target row.
    target_definition = ctx.schema.get_definition(candidate.subject_type)
    if (
        target_definition is None
        or find_relation(target_definition, candidate.optional_relation) is None
    ):
        return False
    new_depth = depth + 1
    if new_depth > ctx.depth_limit:
        raise PermissionDepthExceeded(f"Depth limit {ctx.depth_limit} exceeded")
    result = _stored_row_check(
        backend,
        using,
        constraint=constraint,
        subject=subject,
        action=candidate.optional_relation,
        resource=ObjectRef(candidate.subject_type, candidate.subject_id),
        context=ctx.context,
    )
    if result.result is PermissionResult.HAS_PERMISSION:
        return True
    if result.result is PermissionResult.CONDITIONAL_PERMISSION:
        ctx.missing.update(result.conditional_on)
        return None
    return False


__all__ = ["check_new"]
