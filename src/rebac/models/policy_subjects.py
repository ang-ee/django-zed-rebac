"""SpiceDB's refusal of subject-shape removal while matching tuples remain."""

from typing import Any

from django.db import router

from ..schema.stored import StoredSchema


def removed_subject_errors(before: StoredSchema, after: StoredSchema, using: str) -> list[str]:
    from . import active_relationship_model

    previous = {
        (definition.resource_type, relation.name): set(relation.allowed_subjects)
        for definition in before.schema.definitions
        for relation in definition.relations
    }
    current = {
        (definition.resource_type, relation.name): set(relation.allowed_subjects)
        for definition in after.schema.definitions
        for relation in definition.relations
    }
    model: Any = active_relationship_model()
    if not router.allow_migrate_model(using, model):
        return []
    errors = []
    for (type_, name), subjects in sorted(previous.items()):
        for subject in sorted(subjects - current.get((type_, name), set()), key=repr):
            rows = model.objects.using(using).filter(
                resource_type=type_,
                relation=name,
                subject_type=subject.type,
                optional_subject_relation=subject.relation,
                caveat_name=subject.with_caveat,
            )
            if subject.wildcard:
                rows = rows.filter(subject_id="*")
            else:
                rows = rows.exclude(subject_id="*")
                if subject.id:
                    rows = rows.filter(subject_id=subject.id)
            if count := rows.count():
                shape = subject.type
                if subject.wildcard:
                    shape += ":*"
                elif subject.id:
                    shape += f":{subject.id}"
                if subject.relation:
                    shape += f"#{subject.relation}"
                if subject.with_caveat:
                    shape += f" with {subject.with_caveat}"
                errors.append(
                    f"Cannot remove allowed type {shape} from relation {type_}#{name}: "
                    f"{count} relationship(s) remain. Delete or move those relationships first."
                )
    return errors
