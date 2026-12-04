from contextlib import nullcontext

from django.conf import settings

from rebac import (
    ObjectRef,
    PermissionResult,
    SubjectRef,
    WildcardSubject,
    backend,
    current_evaluator,
    evaluator_scope,
)
from spec.scenarios.data import Subject
from spec.scenarios.library import MODELS
from spec.surfaces.audience import Audience


def observation_scope():
    return evaluator_scope() if settings.SPEC_SCOPE == "request" else nullcontext()


def decision(actor, permission, resource_type, resource_id, context=None):
    arguments = dict(
        subject=SubjectRef.of(actor.type, actor.id, actor.relation),
        action=permission,
        resource=ObjectRef(resource_type, resource_id),
        context=context,
    )
    evaluator = current_evaluator()
    result = (
        evaluator.check(backend(), **arguments)
        if evaluator is not None
        else backend().check_access(**arguments)
    )
    return result.result.value, tuple(sorted(result.conditional_on))


def check(actor: Subject, permission: str, resource_type: str, resource_id: str) -> bool:
    result, missing = decision(actor, permission, resource_type, resource_id)
    assert result != PermissionResult.CONDITIONAL_PERMISSION, missing
    return result == PermissionResult.HAS_PERMISSION


def resources(actor: Subject, permission: str, resource_type: str) -> set[str]:
    queryset = (
        MODELS[resource_type]
        .objects.with_actor(SubjectRef.of(actor.type, actor.id, actor.relation))
        .with_action(permission)
    )
    # Evaluate model instances, exercising public actor scoping and delivery.
    return {str(row.pk) for row in queryset}


def subjects(
    permission: str, resource_type: str, resource_id: str, subject_type: str, context=None
) -> Audience:
    members, excluded, wildcards = set(), set(), set()

    def subject(ref):
        return Subject(ref.subject_type, ref.subject_id, ref.optional_relation)

    for result in backend().lookup_subjects(
        resource=ObjectRef(resource_type, resource_id),
        action=permission,
        subject_type=subject_type,
        context=context,
    ):
        if isinstance(result, WildcardSubject):
            assert result.subject_type == subject_type
            assert isinstance(result.excluded, frozenset)
            wildcards.add(result.subject_type)
            excluded.update(subject(ref) for ref in result.excluded)
        else:
            assert isinstance(result, SubjectRef)
            members.add(subject(result))
    return Audience(frozenset(members), frozenset(excluded), frozenset(wildcards)).normalized()
