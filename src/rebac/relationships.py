"""Public helpers `write_relationships` / `delete_relationships`."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import models, router
from django.db.models import QuerySet

from .resources import model_for_subject_type, stores_rows
from .types import ObjectRef, RelationshipFilter, RelationshipTuple, SubjectRef, Zookie


def _format_target(tup: RelationshipTuple) -> str:
    """Render a relationship's canonical wire string for audit rows."""
    return str(tup)


def write_relationships(writes: Iterable[RelationshipTuple]) -> Zookie:
    """Atomically commit relationship rows. Returns a consistency token."""
    from .actors import current_actor
    from .audit import emit as emit_audit
    from .backends import backend
    from .consistency import record_zookie
    from .models import PermissionAuditEvent

    # Materialise so we can both pass to the backend and audit.
    rows = list(writes)
    zookie = backend().write_relationships(rows)
    # Stash the post-write Zookie in the ambient ContextVar so subsequent
    # reads in this scope auto-upgrade to ``at_least_as_fresh`` — closes
    # the SpiceDB write-then-read staleness window. No-op outside a
    # zookie_scope (e.g. management commands, Celery without the actor
    # propagator hook).
    record_zookie(zookie)

    actor = current_actor()
    for tup in rows:
        emit_audit(
            PermissionAuditEvent.KIND_RELATIONSHIP_GRANT,
            actor=actor,
            origin=actor,
            target_repr=_format_target(tup),
            defer_to_commit=True,
        )
    return zookie


def delete_relationships(filter_: RelationshipFilter) -> Zookie:
    """Atomically delete matching relationship rows."""
    from .actors import current_actor
    from .audit import emit as emit_audit
    from .backends import backend
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    # Snapshot the matched rows BEFORE the delete so we can audit each row's
    # canonical wire string. RelationshipFilter owns the matcher shared with
    # LocalBackend.delete_relationships. The audit projection always uses the
    # denormalized field names (``resource_type``, ``subject_id``, etc.) —
    # the registry manager translates filters internally and the property
    # accessors expose the same names on instances, but for ``.values()``
    # in registry mode we have to project through the FK rows explicitly.
    RelationshipModel = active_relationship_model()
    # ``active_relationship_model`` returns a union of the two storage
    # models; the FK-side lookups below only apply in registry mode
    # (guarded by ``is_registry``). Type as ``QuerySet[Any]`` so the
    # runtime-dispatched field names don't trip static field validation.
    qs: QuerySet[Any] = RelationshipModel.objects.using(
        router.db_for_write(RelationshipModel)
    ).all()
    qs = qs.filter(**filter_.lookups())
    is_registry = RelationshipModel.__name__ == "RelationshipRegistry"
    if is_registry:
        snapshot = [
            {
                "resource_type": row["resource_fk__resource_type"],
                "resource_id": row["resource_fk__resource_id"],
                "relation": row["relation"],
                "subject_type": row["subject_fk__resource_type"],
                "subject_id": row["subject_fk__resource_id"],
                "optional_subject_relation": row["optional_subject_relation"],
                "caveat_name": row["caveat_name"],
            }
            for row in qs.values(
                "resource_fk__resource_type",
                "resource_fk__resource_id",
                "relation",
                "subject_fk__resource_type",
                "subject_fk__resource_id",
                "optional_subject_relation",
                "caveat_name",
            )
        ]
    else:
        snapshot = list(
            qs.values(
                "resource_type",
                "resource_id",
                "relation",
                "subject_type",
                "subject_id",
                "optional_subject_relation",
                "caveat_name",
            )
        )

    zookie = backend().delete_relationships(filter_)
    # Delete is a write — the new state matters for freshness, same as
    # write_relationships above. Record so subsequent reads in scope
    # honour the post-delete state.
    record_zookie(zookie)

    actor = current_actor()
    for row in snapshot:
        tuple_ = RelationshipTuple(
            resource=ObjectRef(row["resource_type"], row["resource_id"]),
            relation=row["relation"],
            subject=SubjectRef.of(
                row["subject_type"], row["subject_id"], row["optional_subject_relation"]
            ),
            caveat_name=row["caveat_name"],
        )
        emit_audit(
            PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
            actor=actor,
            origin=actor,
            target_repr=_format_target(tuple_),
            defer_to_commit=True,
        )
    return zookie


def delete_relationship(tuple_: RelationshipTuple) -> Zookie:
    """Atomically delete exactly one relationship tuple shape.

    The optional subject relation is exact, including empty. Caveat metadata
    does not participate in identity and is ignored.

    No direct SpiceDB equivalent: SpiceDB expresses the same intent through
    ``WriteRelationships`` with an ``OPERATION_DELETE`` update. See
    ``docs/ARCHITECTURE.md``.
    """
    from .actors import current_actor
    from .audit import emit as emit_audit
    from .backends import backend
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    RelationshipModel = active_relationship_model()
    snapshot = list(
        RelationshipModel.objects.using(router.db_for_write(RelationshipModel)).filter(
            resource_type=tuple_.resource.resource_type,
            resource_id=tuple_.resource.resource_id,
            relation=tuple_.relation,
            subject_type=tuple_.subject.subject_type,
            subject_id=tuple_.subject.subject_id,
            optional_subject_relation=tuple_.subject.optional_relation,
        )
    )
    zookie = backend().delete_relationship(tuple_)
    record_zookie(zookie)

    actor = current_actor()
    for _row in snapshot:
        emit_audit(
            PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
            actor=actor,
            origin=actor,
            target_repr=str(_row),
            defer_to_commit=True,
        )
    return zookie


def resolve_subjects(refs: Iterable[SubjectRef | str]) -> dict[SubjectRef, models.Model]:
    """Resolve subject refs whose type maps onto a Django model.

    Inverse of :func:`rebac.actors.to_subject_ref` for model-backed subjects,
    using :func:`rebac.resources.model_for_subject_type`: registered models,
    then the configured user and contrib group types. Unknown subject types and
    missing rows are omitted. ``optional_relation`` is ignored for lookup
    purposes: ``auth/group:eng#member`` and ``auth/group:eng`` both point at
    the same underlying object id.
    """
    refs_by_type: dict[str, list[SubjectRef]] = {}
    for ref in refs:
        if not isinstance(ref, SubjectRef):
            ref = SubjectRef.parse(str(ref))
        refs_by_type.setdefault(ref.subject_type, []).append(ref)

    resolved: dict[SubjectRef, models.Model] = {}
    for subject_type, refs_for_type in refs_by_type.items():
        mapping = model_for_subject_type(subject_type)
        if mapping is None:
            continue
        model, id_attr = mapping
        if not stores_rows(model):
            continue
        ids = {ref.subject_id for ref in refs_for_type}
        rows = model._base_manager.filter(**{f"{id_attr}__in": list(ids)})
        by_id = {str(getattr(row, id_attr)): row for row in rows}
        for ref in refs_for_type:
            row = by_id.get(ref.subject_id)
            if row is not None:
                resolved[ref] = row
    return resolved


def _delete_audited(
    rows: QuerySet[Any], *, actor: SubjectRef | None = None
) -> tuple[int, dict[str, int]]:
    """Delete captured identities and their audit rows in the same transaction."""
    from django.db import transaction

    from .actors import current_actor
    from .audit import emit
    from .models import PermissionAuditEvent

    with transaction.atomic(using=rows.db):
        captured = list(rows.select_for_update())
        result = rows.filter(pk__in=[row.pk for row in captured]).delete()
        actor = actor if actor is not None else current_actor()
        for row in captured:
            emit(
                PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
                actor=actor,
                origin=current_actor(),
                target_repr=str(row),
                defer_to_commit=False,
                using=rows.db,
            )
        return result
