from contextlib import nullcontext

from django.conf import settings

from rebac import (
    ObjectRef,
    PermissionResult,
    SubjectRef,
    backend,
    current_evaluator,
    evaluator_scope,
)
from spec.scenarios.data import Subject
from spec.scenarios.library import MODELS


def observation_scope():
    return evaluator_scope() if settings.SPEC_SCOPE == "request" else nullcontext()


def check(actor: Subject, permission: str, resource_type: str, resource_id: str) -> bool:
    arguments = dict(
        subject=SubjectRef.of(actor.type, actor.id, actor.relation),
        action=permission,
        resource=ObjectRef(resource_type, resource_id),
    )
    evaluator = current_evaluator()
    result = (
        evaluator.check(backend(), **arguments)
        if evaluator is not None
        else backend().check_access(**arguments)
    )
    assert result.result in {PermissionResult.HAS_PERMISSION, PermissionResult.NO_PERMISSION}, (
        result
    )
    return result.result == PermissionResult.HAS_PERMISSION


def resources(actor: Subject, permission: str, resource_type: str) -> set[str]:
    queryset = (
        MODELS[resource_type]
        .objects.with_actor(SubjectRef.of(actor.type, actor.id, actor.relation))
        .with_action(permission)
    )
    # Evaluate model instances, exercising public actor scoping and delivery.
    return {str(row.pk) for row in queryset}


def subjects(
    permission: str, resource_type: str, resource_id: str, subject_type: str
) -> set[Subject]:
    return {
        Subject(subject.subject_type, subject.subject_id, subject.optional_relation)
        for subject in backend().lookup_subjects(
            resource=ObjectRef(resource_type, resource_id),
            action=permission,
            subject_type=subject_type,
        )
    }
