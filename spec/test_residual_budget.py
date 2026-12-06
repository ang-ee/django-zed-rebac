"""A bounded refusal for exponentially large caveat residuals, via public APIs."""

import sqlite3
import tracemalloc
from contextlib import ExitStack
from time import monotonic

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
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
    actor = subject("auth/user:1")
    # The 22-level oracle takes ~33 seconds alone and exceeded 120 under load.
    # Keep the 16-level comparison and both local refusal/memory bounds in PRs.
    if levels == 16 or settings.SPEC_PROFILE == "nightly":
        oracle = SpiceDB(oracle_channel)
        oracle.rpc["timeout"] = 120
        oracle.materialize(scenario)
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
            if settings.SPEC_PROFILE == "nightly":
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
    # The budget once counted rows and ran out near 25,000; only the nightly's 30,000
    # rows reach that. In PRs this is a smoke test: writing and cleaning up the
    # scenario dominates its time, most of all with the registry layout.
    count = 2_000 if settings.SPEC_PROFILE == "pr" else 30_000
    record_property("spec.volume_rows", count)
    owner = "spec/group:child#member" if nested else "spec/doc:1#reader"
    facts = [edge(f"{owner}@auth/user:{index}") for index in range(100, 100 + count)]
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
        if settings.SPEC_PROFILE == "nightly":
            assert elapsed < 5, elapsed


@pytest.mark.parametrize("kind", ["sets", "arrows"])
@pytest.mark.parametrize("count", [128, pytest.param(30_000, marks=pytest.mark.slow)])
def test_irrelevant_caveated_targets_are_batched(oracle_channel, record_property, kind, count):
    if count == 30_000 and settings.SPEC_PROFILE == "pr":
        # The statement bound holds at any size; scenario setup dominates in PRs.
        count = 2_000
    record_property("spec.volume_rows", count)
    owner = "spec/group:root#member" if kind == "sets" else "spec/doc:1#grp"
    qualifier = "#member" if kind == "sets" else ""
    facts = [
        edge(f"{owner}@spec/group:g{index}{qualifier}", caveat="flag", context=(("n", index),))
        for index in range(count)
    ]
    # Some targets have members, but they contain another actor. The remaining
    # targets are empty. Neither kind can contribute to this actor's residual.
    facts.extend(edge(f"spec/group:g{index}#member@auth/user:2") for index in range(0, count, 1000))
    facts.extend(
        [
            edge("spec/doc:1#reader@spec/group:root#member"),
            edge("spec/doc:1#reader@auth/user:1", caveat="flag", context=(("n", -1),)),
        ]
    )
    scenario = world(
        """
        caveat flag(on bool, n int) { on && n >= -1 }
        definition auth/user {}
        definition spec/group {
            relation member: auth/user | spec/group#member with flag
        }
        definition spec/doc {
            relation reader: spec/group#member | auth/user with flag
            relation grp: spec/group with flag
            permission read = (reader + grp->member)
        }
        """,
        facts,
        [Row("spec/doc", "1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    start = monotonic()
    expected = oracle.decision(actor, "read", "spec/doc", "1")
    record_property("spec.irrelevant_oracle_seconds", round(monotonic() - start, 3))
    assert expected == ("CONDITIONAL_PERMISSION", ("on",))
    with materialize(scenario), library.observation_scope():
        start = monotonic()
        with CaptureQueriesContext(connection) as queries:
            assert library.decision(actor, "read", "spec/doc", "1") == expected
            answer = backend().check_bulk_permissions(
                [CheckItem(SubjectRef.of("auth/user", "1"), "read", ObjectRef("spec/doc", "1"))]
            )[0]
            assert (answer.result.value, answer.conditional_on) == expected
        elapsed = monotonic() - start
        record_property("spec.irrelevant_seconds", round(elapsed, 3))
        record_property("spec.irrelevant_statements", len(queries))
        assert len(queries) <= 24, len(queries)
        # Wall time varies with the runner and the storage layout (the registry layout
        # with client binding is far slower on CI); the PR profile asserts answers and
        # statements, and the nightly holds the time bound.
        if settings.SPEC_PROFILE == "nightly":
            assert elapsed < 5, elapsed


@pytest.mark.slow
def test_many_decided_caveat_instances_fit_one_check(oracle_channel, record_property):
    # Every instance is relevant to this actor somewhere. A SQL placeholder per
    # decided key overflows SQLite even when the point question names one row.
    # Only more than 32,766 keys overflow SQLite's placeholders: the nightly's 33,000
    # is the guard; PRs run a smoke test.
    count = 2_000 if settings.SPEC_PROFILE == "pr" else 33_000
    record_property("spec.volume_rows", count)
    scenario = world(
        """
        caveat flag(on bool, n int) { on && n >= 0 }
        definition auth/user {}
        definition spec/item {
            relation reader: auth/user with flag
            permission read = reader
        }
        """,
        [
            edge(f"spec/item:{index}#reader@auth/user:1", caveat="flag", context=(("n", index),))
            for index in range(count)
        ],
    )
    actor = subject("auth/user:1")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope(), ExitStack() as stack:
        if settings.SPEC_PROFILE == "pr" and connection.vendor == "sqlite":
            # Still exceed SQLite's real bind limit at the smaller PR volume.
            # Change it only for the observations, after loading the facts, and
            # restore it before materialize() flushes or the next test runs.
            limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
            previous = connection.connection.setlimit(limit, count - 1)
            stack.callback(connection.connection.setlimit, limit, previous)
        started = monotonic()
        for on in (True, False):
            context = {"on": on}
            assert library.decision(actor, "read", "spec/item", "0", context) == (
                oracle.decision(actor, "read", "spec/item", "0", context)
            )
        record_property("spec.many_instances_seconds", round(monotonic() - started, 3))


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
