"""A bounded refusal for exponentially large caveat residuals, via public APIs."""

import tracemalloc
from time import monotonic

import pytest
from django.contrib.auth import get_user_model
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from rebac import CheckItem, ObjectRef, PermissionDepthExceeded, SubjectRef, backend, check_new
from rebac.drf import RebacPermission
from spec.app.models import Doc
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.contract(
        "DIV.depth-check-raises",
        "DIV.depth-scope-lower-bound",
        "DIV.depth-check-new",
        "SEM.caveat-through-hops",
        "SEM.nested-groups",
        "DIV.residual-budget",
    ),
]


def independent_diamond(levels):
    facts = []
    for level in range(levels):
        for side in range(2):
            for target in range(2):
                facts.append(
                    edge(
                        f"spec/group:g{level}{side}#member@spec/group:g{level + 1}{target}#member",
                        caveat="flag",
                        context=(("x", 4 * level + 2 * side + target + 1),),
                    )
                )
    facts.extend(
        [
            edge(f"spec/group:g{levels}0#member@auth/user:1"),
            edge("spec/doc:1#reader@spec/group:g00#member"),
            edge("spec/doc:1#grp@spec/group:g00"),
        ]
    )
    return world(
        """
        caveat flag(on bool, x int) { on && x > 0 }
        definition auth/user {}
        definition spec/group {
            relation member: auth/user | spec/group#member with flag
        }
        definition spec/doc {
            relation reader: spec/group#member
            relation grp: spec/group
            permission read = reader
            permission via = grp->member
        }
    """,
        facts,
        [Row("spec/doc", "1")],
    )


@pytest.mark.slow
@pytest.mark.parametrize("levels", [16, 22])
def test_independent_caveat_diamond_budget(oracle_channel, record_property, levels):
    scenario = independent_diamond(levels)
    oracle = SpiceDB(oracle_channel)
    # The oracle itself takes tens of seconds at 22 levels; its RPC is outside
    # the local budget. This test owns that one larger RPC deadline.
    oracle.rpc["timeout"] = 120
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    assert oracle.decision(actor, "read", "spec/doc", "1") == (
        "CONDITIONAL_PERMISSION",
        ("on",),
    )
    with materialize(scenario), library.observation_scope():
        question = dict(
            subject=SubjectRef.of("auth/user", "1"),
            action="read",
            resource=ObjectRef("spec/doc", "1"),
        )
        operations = {
            "point": lambda: library.decision(actor, "read", "spec/doc", "1"),
            "bulk": lambda: backend().check_bulk_permissions([CheckItem(**question)]),
            "preflight": lambda: check_new(
                subject=question["subject"],
                resource_type="spec/doc",
                action="via",
                relationships={"grp": [SubjectRef.of("spec/group", "g00")]},
            ),
        }
        for name, operation in operations.items():
            tracemalloc.start()
            started = monotonic()
            try:
                with pytest.raises(PermissionDepthExceeded, match=r"residual.*budget"):
                    operation()
                elapsed = monotonic() - started
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            record_property(f"spec.{name}_seconds", round(elapsed, 3))
            record_property(f"spec.{name}_peak_bytes", peak)
            assert elapsed < 10, (name, elapsed)
            assert peak < 64 * 1024 * 1024, (name, peak)
        assert library.resources(actor, "read", "spec/doc") == set()
        assert (
            set(
                backend().accessible(
                    subject=question["subject"], resource_type="spec/doc", action="read"
                )
            )
            == set()
        )
        assert (
            backend().held(
                subject=question["subject"], resource_type="spec/doc", action="read", ids=["1"]
            )
            == set()
        )
        # Supplying context decides the lower bound, without a residual refusal.
        assert library.decision(actor, "read", "spec/doc", "1", {"on": True}) == (
            "HAS_PERMISSION",
            (),
        )
        assert library.decision(actor, "read", "spec/doc", "1", {"on": False}) == (
            "NO_PERMISSION",
            (),
        )


def test_small_independent_diamond(oracle_channel):
    scenario = independent_diamond(2)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    with materialize(scenario), library.observation_scope():
        assert (
            library.decision(actor, "read", "spec/doc", "1")
            == oracle.decision(actor, "read", "spec/doc", "1")
            == ("CONDITIONAL_PERMISSION", ("on",))
        )


@pytest.mark.contract("COST.residual-caveat-budget")
@pytest.mark.slow
@pytest.mark.parametrize("nested", [False, True], ids=["readers", "nested-members"])
def test_plain_volume_does_not_consume_residual_budget(oracle_channel, record_property, nested):
    owner = "spec/group:child#member" if nested else "spec/doc:1#reader"
    facts = [edge(f"{owner}@auth/user:{index}") for index in range(100, 30_100)]
    facts.append(edge(f"{owner}@auth/user:1", caveat="flag"))
    if nested:
        facts.extend(
            [
                edge("spec/group:parent#member@spec/group:child#member"),
                edge("spec/doc:1#reader@spec/group:parent#member"),
            ]
        )
    scenario = world(
        """
        caveat flag(on bool) { on }
        definition auth/user {}
        definition spec/group {
            relation member: auth/user | auth/user with flag | spec/group#member
        }
        definition spec/doc {
            relation reader: auth/user | auth/user with flag | spec/group#member
            permission read = reader
        }
        """,
        facts,
        [Row("spec/doc", "1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    expected = oracle.decision(actor, "read", "spec/doc", "1")
    assert expected == ("CONDITIONAL_PERMISSION", ("on",))
    with materialize(scenario), library.observation_scope():
        started = monotonic()
        assert library.decision(actor, "read", "spec/doc", "1") == expected
        answers = backend().check_bulk_permissions(
            [
                CheckItem(SubjectRef.of("auth/user", "1"), "read", ObjectRef("spec/doc", "1")),
            ]
        )
        assert (answers[0].result.value, answers[0].conditional_on) == expected
        elapsed = monotonic() - started
        record_property("spec.volume_check_seconds", round(elapsed, 3))
        assert elapsed < 5, elapsed


def test_membership_cache_does_not_filter_arrow_or_enumeration(oracle_channel):
    scenario = world(
        """
        caveat flag(on bool) { on }
        definition auth/user {}
        definition spec/group {
            relation member: auth/user with flag
        }
        definition spec/doc {
            relation grp: spec/group
            permission read = (grp + grp->member)
        }
        """,
        [
            edge("spec/doc:1#grp@spec/group:g"),
            edge("spec/group:g#member@auth/user:1", caveat="flag"),
        ],
        [Row("spec/doc", "1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        assert (
            library.decision(subject("auth/user:1"), "read", "spec/doc", "1")
            == (oracle.decision(subject("auth/user:1"), "read", "spec/doc", "1"))
            == ("CONDITIONAL_PERMISSION", ("on",))
        )
        audience = library.subjects("read", "spec/doc", "1", "spec/group")
        # LookupSubjects requests plain and qualified identities separately.
        for qualifier in ("", "member"):
            assert audience.for_kind(bool(qualifier)) == oracle.subjects(
                "read", "spec/doc", "1", "spec/group", qualifier
            )


@pytest.mark.slow
@pytest.mark.contract("INT.drf-object-permission")
def test_residual_refusal_is_drf_denial():
    # A consumer that already has a row invokes the public object gate. This
    # also observes has_row without importing an undocumented helper.
    class Detail(APIView):
        permission_classes = (RebacPermission,)

        def get(self, request):
            self.check_object_permissions(request, Doc(pk=1))
            return Response({"id": 1})

    with materialize(independent_diamond(16)), library.observation_scope():
        request = APIRequestFactory().get("/docs/1/")
        force_authenticate(request, user=get_user_model().objects.get(pk=1))
        assert Detail.as_view()(request).status_code == 403
