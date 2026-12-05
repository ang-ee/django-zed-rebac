"""Partial CEL context is observed through every public permission decision path."""

import pytest

from rebac import CheckItem, ObjectRef, SubjectRef, backend, check_new
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract(
        "SEM.caveat-partial-context",
        "SEM.caveat-pinned-precedence",
        "SEM.caveat-residual-deterministic",
        "SURF.check-new-arrow-conditional",
    ),
]

CASES = [
    ("a bool, b bool", "a && b", {"a": False}),
    ("a bool, b bool", "a && b", {"b": False}),
    ("a bool, b bool", "a || b", {"a": True}),
    ("a bool, b bool", "a || b", {"b": True}),
    ("a bool, b bool, c bool", "(a && b) || c", {"a": False}),
    ("a bool, b bool, c bool", "(a || b) && c", {"a": True}),
    ("a bool, b bool, c bool", "a ? b : c", {"a": False}),
    ("a bool, b bool, c bool", "(a && b) == c", {"a": False, "c": False}),
    ("count int, a bool, b bool", "(count > 0 && a) || b", {"count": -1}),
    ("a bool, b bool", "!(a && b)", {"a": False}),
    ("a bool, b bool, attrs map<any>", "(a && attrs.enabled) || b", {"a": False}),
]


def normalized(result):
    return result.result.value, tuple(sorted(set(result.conditional_on)))


@pytest.mark.parametrize("parameters,expression,provided", CASES)
@pytest.mark.parametrize("pinned", [False, True])
def test_partial_context_all_surfaces(oracle_channel, parameters, expression, provided, pinned):
    stored = tuple(sorted(provided.items())) if pinned else ()
    scenario = world(
        f"""
        caveat condition({parameters}) {{ {expression} }}
        definition auth/user {{}}
        definition spec/folder {{
            relation reader: auth/user with condition
            permission read = reader
        }}
        definition spec/doc {{
            relation reader: auth/user with condition
            relation parent: spec/folder
            permission read = reader
            permission via = parent->read
        }}
    """,
        [
            edge("spec/doc:1#reader@auth/user:1", caveat="condition", context=stored),
            edge("spec/folder:1#reader@auth/user:1", caveat="condition", context=stored),
            edge("spec/doc:1#parent@spec/folder:1"),
        ],
        [Row("spec/folder", "1"), Row("spec/doc", "1")],
    )
    actor = subject("auth/user:1")
    ref = SubjectRef.of(actor.type, actor.id)
    context = None if pinned else provided
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = oracle.decision(actor, "read", "spec/doc", "1", context)
    expected = expected[0], tuple(sorted(set(expected[1])))
    with materialize(scenario), library.observation_scope():
        for permission in ("read", "via"):
            assert library.decision(actor, permission, "spec/doc", "1", context) == expected
            question = dict(
                subject=ref, action=permission, resource=ObjectRef("spec/doc", "1"), context=context
            )
            assert normalized(backend().check_access(**question)) == expected
            assert (
                normalized(backend().check_bulk_permissions([CheckItem(**question)])[0]) == expected
            )
            ids = oracle.resources(actor, permission, "spec/doc", context)
            assert ids == ({"1"} if expected[0] == "HAS_PERMISSION" else set())
            assert (
                set(
                    backend().accessible(
                        subject=ref, action=permission, resource_type="spec/doc", context=context
                    )
                )
                == ids
            )
            assert (
                backend().held(
                    subject=ref,
                    action=permission,
                    resource_type="spec/doc",
                    ids=["1"],
                    context=context,
                )
                == ids
            )
            assert backend().held_many(
                subject=ref,
                actions=[permission],
                resource_type="spec/doc",
                ids=["1"],
                context=context,
            ) == {permission: ids}
            assert library.subjects(permission, "spec/doc", "1", "auth/user", context) == (
                oracle.subjects(permission, "spec/doc", "1", "auth/user", context=context)
            )
            if pinned:
                assert library.resources(actor, permission, "spec/doc") == ids
        assert (
            normalized(
                check_new(
                    subject=ref,
                    action="via",
                    resource_type="spec/doc",
                    relationships={"parent": [SubjectRef.of("spec/folder", "1")]},
                    context=context,
                )
            )
            == expected
        )
