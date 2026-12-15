"""Public helpers `write_relationships` / `delete_relationships`."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

from django.db import connections, models, router
from django.db.models import QuerySet
from django.db.models.functions import Collate

from ._identity_collation import binary_collation
from .resources import model_for_subject_type, stores_rows
from .types import RelationshipFilter, RelationshipTuple, SubjectRef, Zookie

if TYPE_CHECKING:
    from .models import RelationshipRows


def _identity(tuple_: RelationshipTuple) -> dict[str, str]:
    from .models.relationship import _wire_identity

    return _wire_identity(tuple_)


def _binary_order(using: str, **aliases: str) -> tuple[Collate, ...]:
    from .models.relationship import WIRE_IDENTITY_FIELDS

    connection = connections[using]
    collation = binary_collation(connection)
    fields = (*WIRE_IDENTITY_FIELDS[:-1], "subject_relation")
    return tuple(Collate(aliases.get(field, field), collation) for field in fields)


def _capture(rows: QuerySet[Any], *, metadata: bool = True) -> list[Any]:
    from .models.relationship import WIRE_PROJECTION_FIELDS, _tuple_of

    projected = (
        cast(Any, rows).wire_projection(identity_probes=True).values("pk", *WIRE_PROJECTION_FIELDS)
    )
    locked = projected.order_by(*_binary_order(rows.db)).select_for_update(
        of=("self",) if connections[rows.db].features.has_select_for_update_of else ()
    )
    if not metadata:
        return list(locked.values_list("pk", flat=True))
    return [(row["pk"], _tuple_of(row)) for row in locked]


def _identity_order(tuple_: RelationshipTuple) -> tuple[bytes, ...]:
    return tuple(value.encode("utf-8") for value in _identity(tuple_).values())


def relationship_rows(
    tuples: Iterable[RelationshipTuple], *, using: str | None = None
) -> Iterator[RelationshipRows]:
    """Yield exact, lockable batches in the same binary identity order as TOUCH."""
    from .models import active_relationship_model
    from .watch import by_key

    requested = {item.canonical_key(): item for item in tuples}
    if not requested:
        return
    manager = active_relationship_model().objects.get_queryset()
    manager = manager.using(using or manager.db).select_related(None)
    probes = manager._wire_identity_probes()
    aliases = {name: f"_wire_{name}" for name in probes}
    ordered = manager.annotate(**{aliases[name]: probe for name, probe in probes.items()}).order_by(
        *_binary_order(manager.db, subject_relation="optional_subject_relation", **aliases)
    )
    if connections[manager.db].features.has_select_for_update_of:
        ordered.query.select_for_update_of = ("self",)

    for batch in batched(
        sorted(requested.values(), key=_identity_order),
        manager._snapshot_batch_size(),
        strict=False,
    ):
        # The native probes only narrow the possible primary keys. The final
        # statement must still see the complete wire key before returning or
        # locking a row, even if an endpoint or a caveat changed in between.
        candidates = manager._identity_rows(batch, manager._identity_refs(batch), metadata=False)
        keys = list(candidates.values_list("id", flat=True))
        exact = models.Q()
        for item in batch:
            exact |= manager._identity_recheck(item) & models.Q(caveat_name=item.caveat_name)
        for _, rows in by_key(ordered.filter(exact), keys):
            yield rows


def _metadata(row: Any) -> dict[str, Any]:
    return {
        "caveat_name": row.caveat_name,
        "caveat_context": row.caveat_context,
        "expires_at": row.expires_at.isoformat() if row.expires_at is not None else None,
    }


def _snapshots(
    manager: RelationshipRows,
    tuples: list[RelationshipTuple],
    refs: Mapping[tuple[str, str], int],
) -> dict[tuple[str, ...], RelationshipTuple]:
    """Read after-images in bounded batches; the write owner already holds locks."""
    from .models.relationship import _tuple_of

    stored = {}
    ordered = sorted(tuples, key=_identity_order)
    for batch in batched(ordered, manager._snapshot_batch_size(), strict=False):
        requested = {tuple(_identity(tuple_).values()) for tuple_ in batch}
        for row in sorted(
            (
                _tuple_of(values)
                for values in manager._identity_rows(batch, refs).wire_projection(
                    identity_probes=True
                )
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
    auditing: bool | None = None,
) -> None:
    from .actors import current_actor
    from .audit import _row_kwargs, audit_enabled
    from .models import PermissionAuditEvent

    if not audit_enabled(auditing):
        return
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
    """Atomically TOUCH relationships, recording stored before/after when audit is on."""
    from django.db import transaction

    from .audit import _audit_alias, audit_enabled
    from .backends import backend
    from .consistency import record_zookie
    from .models import PermissionAuditEvent, active_relationship_model

    # Missing rows have no snapshot lock; order their inserts consistently too.
    rows = sorted(writes, key=_identity_order)
    model = active_relationship_model()
    using = router.db_for_write(model)
    auditing = audit_enabled()
    alias = _audit_alias(using) if auditing else using
    with transaction.atomic(using=using):
        manager = model.objects.get_queryset().using(using)
        before: dict[tuple[str, ...], dict[str, Any]] = {}
        refs: dict[tuple[str, str], int] = {}
        zookie = backend().write_relationships(
            rows, _before=before if auditing else None, _resolved_refs=refs if auditing else None
        )
        if auditing:
            after = _snapshots(manager, rows, refs)
            _audit_rows(
                PermissionAuditEvent.KIND_RELATIONSHIP_GRANT,
                ((stored, before.get(key), _metadata(stored)) for key, stored in after.items()),
                using=alias,
                auditing=auditing,
            )
    record_zookie(zookie)
    return zookie


def delete_relationships(filter_: RelationshipFilter) -> Zookie:
    """Delete captured filter matches atomically; record revokes when audit is on."""
    from .backends import backend
    from .consistency import record_zookie

    zookie = backend()._delete_relationships(filter_, _delete_audited)
    record_zookie(zookie)
    return zookie


def delete_relationship(tuple_: RelationshipTuple) -> Zookie:
    """Delete exactly one identity, recording its revoke when audit is on.

    The subject relation matches exactly. Caveat and expiry metadata are ignored.
    This is SpiceDB WriteRelationships with OPERATION_DELETE, exposed as a
    single-identity convenience method.
    """
    from .backends import backend
    from .consistency import record_zookie

    zookie = backend()._delete_relationship(tuple_, _delete_audited)
    record_zookie(zookie)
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
    if isinstance(refs, (set, frozenset)):
        refs = sorted(refs, key=str)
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
        rows = model._base_manager.filter(**{f"{id_attr}__in": sorted(ids)})
        by_id = {str(getattr(row, id_attr)): row for row in rows}
        for ref in refs_for_type:
            row = by_id.get(ref.subject_id)
            if row is not None:
                resolved[ref] = row
    return resolved


def _delete_audited(
    rows: QuerySet[Any], *, actor: SubjectRef | None = None, auditing: bool | None = None
) -> tuple[int, dict[str, int]]:
    """Lock identities in order, delete bounded key batches, and optionally audit.

    ``auditing`` carries the owning operation's decision when one delete spans
    several calls; ``None`` decides here.
    """
    from django.db import transaction

    from .audit import _audit_alias, audit_enabled
    from .models import PermissionAuditEvent

    auditing = audit_enabled(auditing)
    alias = _audit_alias(rows.db) if auditing else rows.db
    with transaction.atomic(using=rows.db):
        captured = _capture(rows, metadata=auditing)
        keys = [pk for pk, _ in captured] if auditing else captured
        # Delete exactly the captured keys, without repeating the caller's
        # predicates (and their parameters) in every bounded statement.
        size = min(1000, connections[rows.db].ops.bulk_batch_size([rows.model._meta.pk], keys))
        total = 0
        counts: dict[str, int] = {}
        for batch in batched(keys, max(1, size), strict=False):
            deleted, labels = (
                rows.model._default_manager.using(rows.db).filter(pk__in=batch).delete()
            )
            total += deleted
            for label, count in labels.items():
                counts[label] = counts.get(label, 0) + count
        _audit_rows(
            PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
            ((row, _metadata(row), None) for _, row in captured),
            using=alias,
            actor=actor,
            auditing=auditing,
        )
        return total, counts
