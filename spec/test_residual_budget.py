"""A bounded refusal for exponentially large caveat residuals, via public APIs."""

import tracemalloc
from time import monotonic

import pytest

from rebac import CheckItem, ObjectRef, PermissionDepthExceeded, SubjectRef, backend, check_new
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
