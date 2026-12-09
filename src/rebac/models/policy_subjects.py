"""Refuse policy changes that discard still-present declared relationships."""

from datetime import datetime
from typing import Any

from django.db import router
from django.db.models import Q

from ..field_backing import resolve_field_backing
from ..schema.ast import AllowedSubject
from ..schema.stored import StoredSchema
from ..schema.walker import subject_shape_q


def _shape(subject: AllowedSubject) -> str:
    shape = subject.type
    if subject.wildcard:
        shape += ":*"
    elif subject.id:
        shape += f":{subject.id}"
    if subject.relation:
        shape += f"#{subject.relation}"
    if subject.with_caveat:
        shape += f" with {subject.with_caveat}"
    return shape


def removed_subject_errors(
    before: StoredSchema, after: StoredSchema, using: str, *, at: datetime
) -> list[str]:
    from . import active_relationship_model

    previous = {
        (definition.resource_type, relation.name): (definition, relation)
        for definition in before.schema.definitions
        for relation in definition.relations
    }
    current = {
        (definition.resource_type, relation.name): relation
        for definition in after.schema.definitions
        for relation in definition.relations
    }
    changed = [
        key for key, (_, relation) in sorted(previous.items()) if relation != current.get(key)
    ]
    if not changed:
        return []
    model: Any = active_relationship_model()
    alias = router.db_for_write(model)
    if alias != using:
        return [
            f"Policy writes on {using!r} but relationships live on {alias!r}; "
            "change policy and relationships on one database."
        ]
    if not router.allow_migrate_model(alias, model):
        return [
            f"Cannot check relationships: the router does not migrate {model._meta.label} on {alias!r}."
        ]
    errors = []
    for type_, name in changed:
        definition, old = previous[type_, name]
        new = current.get((type_, name))
        rows = model.objects.using(alias).filter(resource_type=type_, relation=name)
        if new is None:
            if count := rows.count():
                errors.append(
                    f"Cannot delete relation {type_}#{name}: {count} relationship(s) remain. "
                    "Delete the tuples first or use --prune-stale."
                )
        elif old.backing is None and new.backing is not None:
            if count := rows.count():
                errors.append(
                    f"Cannot add a backing to relation {type_}#{name}: "
                    f"{count} relationship(s) remain. Delete the tuples first or use --prune-stale."
                )

        remaining = set(new.allowed_subjects) if new is not None else set()
        covered = Q(pk__in=[])
        for subject in sorted(remaining, key=repr):
            covered |= subject_shape_q(subject)
        if old.with_expiration and new is not None and not new.with_expiration:
            expiring = rows.filter(expires_at__isnull=False)
            if count := expiring.count():
                expired = expiring.filter(expires_at__lte=at).count()
                shapes = " | ".join(
                    f"{_shape(subject)} with expiration"
                    for subject in sorted(set(old.allowed_subjects), key=repr)
                )
                errors.append(
                    f"Cannot remove allowed type {shapes} from relation {type_}#{name}: "
                    f"{count} expiring tuple(s) remain ({expired} already expired). "
                    "Delete those tuples first or use --prune-stale."
                )
        for subject in sorted(set(old.allowed_subjects), key=repr):
            candidates = rows.filter(subject_shape_q(subject))
            if not old.with_expiration:
                candidates = candidates.filter(expires_at__isnull=True)
            if new is not None and subject not in remaining:
                if count := candidates.exclude(covered).count():
                    errors.append(
                        f"Cannot remove allowed type {_shape(subject)} from relation {type_}#{name}: "
                        f"{count} relationship(s) remain. Delete or move those relationships first."
                    )
        # Count the old GFK's projection, including dangling targets. The old
        # filters select the declaring rows; this never mutates application data.
        removed_types = {s.type for s in old.allowed_subjects} - {s.type for s in remaining}
        if removed_types and old.backing is not None:
            for arm in resolve_field_backing(definition, old):
                if arm.generic is None or arm.allowed.type not in removed_types:
                    continue
                pointers = arm.source_model._base_manager.using(using).filter(
                    Q(**arm.filters) & arm.generic_q(using, exists=False),
                    **{f"{arm.path}__isnull": False},
                )
                if count := pointers.distinct().count():
                    errors.append(
                        f"Cannot remove allowed type {_shape(arm.allowed)} from relation "
                        f"{type_}#{name}: {count} generic relationship(s) remain. "
                        "Clear or move those GenericForeignKey pointers first."
                    )
    return errors
