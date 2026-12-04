"""Public helpers `write_relationships` / `delete_relationships`."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import models, router
from django.db.models import QuerySet

from .resources import model_for_subject_type, stores_rows
from .types import RelationshipFilter, RelationshipTuple, SubjectRef, Zookie


def _identity(tuple_: RelationshipTuple) -> dict[str, str]:
    return {
        "resource_type": tuple_.resource.resource_type,
        "resource_id": tuple_.resource.resource_id,
        "relation": tuple_.relation,
        "subject_type": tuple_.subject.subject_type,
        "subject_id": tuple_.subject.subject_id,
        "optional_subject_relation": tuple_.subject.optional_relation,
    }


def _capture(rows: QuerySet[Any]) -> list[Any]:
    # RelationshipRegistry's manager already joins both identity foreign keys.
    return list(rows.select_for_update())


def _metadata(row: Any) -> dict[str, Any]:
    return {
        "caveat_name": row.caveat_name,
        "caveat_context": row.caveat_context,
        "expires_at": row.expires_at.isoformat() if row.expires_at is not None else None,
    }


def write_relationships(writes: Iterable[RelationshipTuple]) -> Zookie:
    """Atomically TOUCH relationships and their stored before/after audit records."""
    from django.db import transaction

    from .actors import current_actor
    from .audit import _audit_alias, emit
    from .backends import backend
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    rows = list(writes)
    model = active_relationship_model()
    using = router.db_for_write(model)
    _audit_alias(using)
    with transaction.atomic(using=using):
        manager = model.objects.using(using)
        before = []
        for tup in rows:
            captured = _capture(manager.filter(**_identity(tup)))
            before.append(_metadata(captured[0]) if captured else None)
        zookie = backend().write_relationships(rows)
        for tup, previous in zip(rows, before, strict=True):
            stored = _capture(manager.filter(**_identity(tup)))[0]
            emit(
                PermissionAuditEvent.KIND_RELATIONSHIP_GRANT,
                actor=current_actor(),
                origin=current_actor(),
                target_repr=str(stored),
                before=previous,
                after=_metadata(stored),
                defer_to_commit=False,
                using=using,
            )
    record_zookie(zookie)
    return zookie


def _delete_relationships(lookups: dict[str, Any], delete: Any) -> Zookie:
    from django.db import transaction

    from .actors import current_actor
    from .audit import _audit_alias, emit
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    model = active_relationship_model()
    using = router.db_for_write(model)
    _audit_alias(using)
    with transaction.atomic(using=using):
        captured = _capture(model.objects.using(using).filter(**lookups))
        zookie: Zookie = delete()
        for row in captured:
            emit(
                PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
                actor=current_actor(),
                origin=current_actor(),
                target_repr=str(row),
                before=_metadata(row),
                defer_to_commit=False,
                using=using,
            )
    record_zookie(zookie)
    return zookie


def delete_relationships(filter_: RelationshipFilter) -> Zookie:
    """Atomically delete and audit rows selected by a relationship filter."""
    from .backends import backend

    return _delete_relationships(filter_.lookups(), lambda: backend().delete_relationships(filter_))


def delete_relationship(tuple_: RelationshipTuple) -> Zookie:
    """Delete and audit exactly one identity, including the exact subject relation.

    Caveat and expiry metadata are ignored. This is SpiceDB WriteRelationships
    with OPERATION_DELETE, exposed as a single-identity convenience method.
    """
    from .backends import backend

    return _delete_relationships(_identity(tuple_), lambda: backend().delete_relationship(tuple_))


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
    """Capture identities together, delete and bulk-audit in their transaction."""
    from django.db import transaction

    from .actors import current_actor
    from .audit import _audit_alias, _row_kwargs
    from .models import PermissionAuditEvent

    alias = _audit_alias(rows.db)
    with transaction.atomic(using=rows.db):
        captured = _capture(rows)
        result = rows.filter(pk__in=[row.pk for row in captured]).delete()
        actor = actor if actor is not None else current_actor()
        PermissionAuditEvent.objects.using(alias).bulk_create(
            [
                PermissionAuditEvent(
                    **_row_kwargs(
                        kind=PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
                        actor=actor,
                        origin=current_actor(),
                        target_repr=str(row),
                        before=_metadata(row),
                        after=None,
                        reason="",
                    )
                )
                for row in captured
            ],
            batch_size=1000,
        )
        return result
