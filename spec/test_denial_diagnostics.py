"""Diagnostics distinguish undeclared actors from the built-in anonymous actor."""

import pytest

from rebac import CheckItem, ObjectRef, SubjectRef, anonymous_actor, backend
from spec.scenarios.divergences import recursive_chain
from spec.scenarios.library import materialize
from spec.surfaces import library

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("DIV.unlisted-unknown-type-action", "DIV.cycle-self-fk"),
]


def test_anonymous_denial_is_not_unknown_type():
    with materialize(recursive_chain(1, field=True)), library.observation_scope():
        question = dict(
            subject=anonymous_actor(), action="read", resource=ObjectRef("spec/folder", "2")
        )
        for answer in (
            backend().check_access(**question),
            *backend().check_bulk_permissions([CheckItem(**question)]),
        ):
            assert answer.result.value == "NO_PERMISSION"
            assert answer.reason is None


def test_unknown_type_on_cycle_is_diagnostic_denial():
    with materialize(recursive_chain(1, field=True, cycle=True)), library.observation_scope():
        question = dict(
            subject=SubjectRef.of("spec/missing", "1"),
            action="read",
            resource=ObjectRef("spec/folder", "1"),
        )
        for answer in (
            backend().check_access(**question),
            *backend().check_bulk_permissions([CheckItem(**question)]),
        ):
            assert answer.result.value == "NO_PERMISSION"
            assert answer.reason == "unknown subject type: spec/missing"
