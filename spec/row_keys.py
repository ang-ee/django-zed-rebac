"""Shared observations of the compiled and keys scopes."""

from collections import Counter
from contextlib import contextmanager

import pytest
from django.db import connections
from django.test import override_settings

from rebac import SubjectRef, backend
from rebac.testing import count_scopes
from spec.app.models import Doc

DOC = "spec/doc"
USER = SubjectRef.of("auth/user", "1")
OTHER = SubjectRef.of("auth/user", "2")
READ = (DOC, "read")
IDS = ("1", "2", "3", "4")


@pytest.fixture(autouse=True)
def compiled_candidates(settings):
    settings.REBAC_BOUNDED_WALK = False
    settings.REBAC_EVALUATOR_SCOPE_REUSE = False
    settings.REBAC_TRUSTED_IDS = False
    settings.REBAC_CONSTANT_ARM_REACH = False


def rows(actor=USER, action="read", model=Doc):
    return (
        model.objects.with_actor(actor)
        .with_action(action)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def sweep(actor, action, *, model=Doc, ids=(*IDS, "99")):
    selection = rows(actor, action, model)
    candidates = dict(subject=actor, resource_type=model._meta.rebac_resource_type, ids=ids)
    return (
        Counter(selection.all()),
        set(selection.all()),
        selection.count(),
        selection.exists(),
        backend().held(action=action, **candidates),
        backend().held_many(actions=[action], **candidates)[action],
    )


@contextmanager
def capture(mode="keys", using="default"):
    statements = []

    def observe(execute, sql, params, many, context):
        statements.append((sql, len(params or ())))
        return execute(sql, params, many, context)

    with (
        override_settings(REBAC_ROW_SCOPE=mode),
        connections[using].execute_wrapper(observe),
        count_scopes(using=using) as counts,
    ):
        yield counts, statements


def compare(reason, run=None, *, key=READ, origin="root", using="default"):
    """Check the compiled result AND the fallback statement, on a build and on reuse."""
    run = run or (lambda: list(rows()))
    with capture(False, using) as (_, original):
        control = run()
    with capture("keys", using) as (counts, actual):
        assert run() == control
        assert run() == control
    assert counts.dispatched == {(*key, origin, "compiled:" + reason): 2}
    assert actual == original * 2
    return control
