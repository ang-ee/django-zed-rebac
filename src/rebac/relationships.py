"""Public helpers `write_relationships` / `delete_relationships`."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

from django.db import connections, models, router
from django.db.models import QuerySet
from django.db.models.functions import Collate

from .resources import model_for_subject_type, stores_rows
from .types import ObjectRef, RelationshipFilter, RelationshipTuple, SubjectRef, Zookie

if TYPE_CHECKING:
    from .models.relationship import RelationshipQuerySet, RelationshipRegistryQuerySet

_IDENTITY_FIELDS = (
    "resource_type",
    "resource_id",
    "relation",
    "subject_type",
    "subject_id",
    "optional_subject_relation",
)


def _identity(tuple_: RelationshipTuple) -> dict[str, str]:
    from .models.relationship import _wire_identity

    return _wire_identity(tuple_)


def _stored_tuple(row: dict[str, Any]) -> RelationshipTuple:
    return RelationshipTuple(
        ObjectRef(row["resource_type"], row["resource_id"]),
        row["relation"],
        SubjectRef.of(row["subject_type"], row["subject_id"], row["subject_relation"]),
        caveat_name=row["caveat_name"],
        caveat_context=row["caveat_context"],
        expires_at=row["expires_at"],
    )


def _capture(rows: QuerySet[Any]) -> list[tuple[int, RelationshipTuple]]:
    from .models.relationship import WIRE_PROJECTION_FIELDS

    # Batch boundaries and row locks must share one order. A locale collation
    # can reverse two identities that fall on opposite sides of a batch.
    collation = {
        "postgresql": "C",
        "sqlite": "BINARY",
        "mysql": "utf8mb4_0900_bin",
    }[connections[rows.db].vendor]
    fields = (*_IDENTITY_FIELDS[:-1], "subject_relation")
    projected = (
        cast(Any, rows).wire_projection(identity_probes=True).values("pk", *WIRE_PROJECTION_FIELDS)
    )
    return [
        (row["pk"], _stored_tuple(row))
        for row in projected.order_by(
            *(Collate(field, collation) for field in fields)
        ).select_for_update(of=("self",))
    ]


def _identity_order(tuple_: RelationshipTuple) -> tuple[bytes, ...]:
    return tuple(value.encode("utf-8") for value in _identity(tuple_).values())


def _metadata(row: Any) -> dict[str, Any]:
    return {
        "caveat_name": row.caveat_name,
        "caveat_context": row.caveat_context,
        "expires_at": row.expires_at.isoformat() if row.expires_at is not None else None,
    }


def _snapshots(
    manager: RelationshipQuerySet | RelationshipRegistryQuerySet, tuples: list[RelationshipTuple]
) -> dict[tuple[str, ...], RelationshipTuple]:
    """Read after-images in bounded batches; the write owner already holds locks."""
    stored = {}
    ordered = sorted(tuples, key=_identity_order)
    for batch in batched(ordered, manager._snapshot_batch_size(), strict=False):
        requested = {tuple(_identity(tuple_).values()) for tuple_ in batch}
        for row in sorted(
            (
                _stored_tuple(manager._snapshot_wire(values))
                for values in manager._matching_identities(batch, wire=True)
            ),
            key=_identity_order,
        ):
            key = tuple(_identity(row).values())
            if key in requested:
                stored[key] = row
    return stored


def _audit_rows(
    kind: str,
    rows: Iterable[tuple[Any, dict[str, Any] | None, dict[str, Any] | None]],
    *,
    using: str,
    actor: SubjectRef | None = None,
) -> None:
    from .actors import current_actor
    from .audit import _row_kwargs
    from .models import PermissionAuditEvent

    actor = actor if actor is not None else current_actor()
    PermissionAuditEvent.objects.using(using).bulk_create(
        [
            PermissionAuditEvent(
                **_row_kwargs(
                    kind=kind,
                    actor=actor,
                    origin=current_actor(),
                    target_repr=str(row),
                    before=before,
                    after=after,
                    reason="",
                )
            )
            for row, before, after in rows
        ],
        batch_size=1000,
    )


def write_relationships(writes: Iterable[RelationshipTuple]) -> Zookie:
    """Atomically TOUCH relationships and their stored before/after audit records."""
    from django.db import transaction

    from .audit import _audit_alias
    from .backends import backend
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    # Missing rows have no snapshot lock; order their inserts consistently too.
    rows = sorted(writes, key=_identity_order)
    model = active_relationship_model()
    using = router.db_for_write(model)
    alias = _audit_alias(using)
    with transaction.atomic(using=using):
        manager = model.objects.get_queryset().using(using)
        before: dict[tuple[str, ...], dict[str, Any]] = {}
        zookie = backend().write_relationships(rows, _before=before)
        after = _snapshots(manager, rows)
        _audit_rows(
            PermissionAuditEvent.KIND_RELATIONSHIP_GRANT,
            ((stored, before.get(key), _metadata(stored)) for key, stored in after.items()),
            using=alias,
        )
    record_zookie(zookie)
    return zookie


def _delete_relationships(lookups: dict[str, Any], delete: Any) -> Zookie:
    from django.db import transaction

    from .audit import _audit_alias
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    model = active_relationship_model()
    using = router.db_for_write(model)
    alias = _audit_alias(using)
    with transaction.atomic(using=using):
        captured = _capture(model.objects.get_queryset().using(using)._identity_filter(lookups))
        zookie: Zookie = delete()
        _audit_rows(
            PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
            ((row, _metadata(row), None) for _, row in captured),
            using=alias,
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

    from .audit import _audit_alias
    from .models import PermissionAuditEvent

    alias = _audit_alias(rows.db)
    with transaction.atomic(using=rows.db):
        captured = _capture(rows)
        # Delete exactly the captured keys, without repeating the caller's
        # predicates (and their parameters) in every bounded statement.
        size = min(1000, connections[rows.db].ops.bulk_batch_size([rows.model._meta.pk], captured))
        total = 0
        counts: dict[str, int] = {}
        for batch in batched(captured, max(1, size), strict=False):
            deleted, labels = (
                rows.model._default_manager.using(rows.db)
                .filter(pk__in=[pk for pk, _ in batch])
                .delete()
            )
            total += deleted
            for label, count in labels.items():
                counts[label] = counts.get(label, 0) + count
        _audit_rows(
            PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
            ((row, _metadata(row), None) for _, row in captured),
            using=alias,
            actor=actor,
        )
        return total, counts
