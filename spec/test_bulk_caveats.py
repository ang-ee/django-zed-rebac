"""Bulk caveat preparation shares work without widening its actor/context scope."""

import grpc
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from rebac import CaveatUnsupportedError, CheckItem, ObjectRef, SubjectRef, backend
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.contract("SURF.bulk-equals-check", "COST.bulk-shared", "COST.caveat-one-query"),
]


def bulk_items(questions):
    return [
        CheckItem(
            SubjectRef.of(actor.type, actor.id, actor.relation),
            permission,
            ObjectRef(type_, id_),
            context,
        )
        for actor, permission, type_, id_, context in questions
    ]


def decisions(answers):
    return [(answer.result.value, tuple(sorted(answer.conditional_on))) for answer in answers]


@pytest.mark.slow
@pytest.mark.parametrize("count", [1, 50])
@pytest.mark.parametrize("nested", [False, True], ids=["scalar", "nested-json"])
def test_bulk_caveat_preparation_statement_budget(oracle_channel, record_property, count, nested):
    parameter = "args map<bool>" if nested else "on bool"
    expression = "args.on" if nested else "on"
    context = {"args": {"on": True}} if nested else {"on": True}
    context["n"] = "invalid-for-the-unasked-actor"
    scenario = world(
        f"""
        caveat gate({parameter}, tag int) {{ {expression} && tag > 0 }}
        caveat other(n int) {{ n > 0 }}
        definition spec/person {{}}
        definition spec/item {{
            relation reader: spec/person with gate | spec/person with other
            permission read = reader
        }}
        """,
        [
            *(
                edge(
                    f"spec/item:1#reader@spec/person:{index}",
                    caveat="gate",
                    context=(("tag", 1),),
                )
                for index in range(1, count + 1)
            ),
            edge("spec/item:1#reader@spec/person:unasked", caveat="other"),
        ],
    )
    questions = [
        (subject(f"spec/person:{index}"), "read", "spec/item", "1", dict(context))
        for index in range(1, count + 1)
    ]
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = oracle.bulk(questions)
    assert expected == [("HAS_PERMISSION", ())] * count
    with materialize(scenario), library.observation_scope():
        local = backend()
        items = bulk_items(questions)
        # Warm policy and actor profiles through public point checks. Caveat
        # preparation itself must still read current rows for the bulk call.
        assert (
            decisions(
                local.check_access(
                    subject=item.subject,
                    action=item.action,
                    resource=item.resource,
                    context=item.context,
                )
                for item in items
            )
            == expected
        )
        with CaptureQueriesContext(connection) as queries:
            actual = decisions(local.check_bulk_permissions(items))
        assert actual == expected
        record_property("spec.bulk_caveat_statements", len(queries))
        assert len(queries) <= 2, len(queries)


@pytest.mark.parametrize("path", ["sets", "arrows"])
def test_bulk_caveat_actor_union_through_hops(oracle_channel, path):
    expression = "viewer" if path == "sets" else "grp->member"
    scenario = world(
        f"""
        caveat flag(on bool) {{ on }}
        caveat other(n int) {{ n > 0 }}
        definition spec/person {{}}
        definition spec/group {{
            relation member: spec/person | spec/group#member
        }}
        definition spec/item {{
            relation viewer: spec/group#member with flag | spec/group#member with other
            relation grp: spec/group with flag | spec/group with other
            permission read = {expression}
        }}
        """,
        [
            edge("spec/group:a#member@spec/person:1"),
            edge("spec/group:b#member@spec/group:child#member"),
            edge("spec/group:child#member@spec/person:2"),
            edge("spec/group:unasked#member@spec/person:3"),
            *(
                edge(f"spec/item:1#viewer@spec/group:{group}#member", caveat="flag", context=pinned)
                for group, pinned in (("a", ()), ("b", (("on", True),)))
            ),
            *(
                edge(f"spec/item:1#grp@spec/group:{group}", caveat="flag", context=pinned)
                for group, pinned in (("a", ()), ("b", (("on", True),)))
            ),
            edge("spec/item:1#viewer@spec/group:unasked#member", caveat="other"),
            edge("spec/item:1#grp@spec/group:unasked", caveat="other"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        # Actor 2's pinned condition must not be lost by preparing for actor 1
        # alone. Actor 4 must not inherit either actor's membership. Actor 3's
        # incompatible parameter remains outside the preparation union.
        for context in (
            {"n": "unasked"},
            {"on": True, "n": "unasked"},
            {"on": False, "n": "unasked"},
        ):
            questions = [
                (subject(f"spec/person:{actor}"), "read", "spec/item", "1", context)
                for actor in ("1", "2", "4", "2")
            ]
            expected = oracle.bulk(questions)
            with CaptureQueriesContext(connection) as queries:
                assert (
                    decisions(backend().check_bulk_permissions(bulk_items(questions))) == expected
                )
            # Independently bound actors share one statement-local MySQL hint,
            # without warning 3126 for conflicting/duplicated hints.
            assert all(
                query["sql"].count("SET_VAR(cte_max_recursion_depth") <= 1 for query in queries
            )
            assert [library.decision(*question) for question in questions] == expected


def test_bulk_caveat_permission_and_context_groups(oracle_channel):
    scenario = world(
        """
        caveat flag(on bool) { on }
        caveat number(n int) { n > 0 }
        definition spec/person {}
        definition spec/item {
            relation reader: spec/person with flag
            relation writer: spec/person with number
            permission read = reader
            permission write = writer
        }
        """,
        [
            *(
                edge(f"spec/item:1#reader@spec/person:{actor}", caveat="flag")
                for actor in ("1", "2")
            ),
            *(
                edge(f"spec/item:1#writer@spec/person:{actor}", caveat="number")
                for actor in ("1", "2")
            ),
        ],
    )
    questions = [
        (subject("spec/person:2"), "write", "spec/item", "1", {"n": 1, "on": "unused"}),
        (subject("spec/person:1"), "read", "spec/item", "1", {"on": False}),
        (subject("spec/person:2"), "read", "spec/item", "1", {"on": True, "n": "unused"}),
        (subject("spec/person:1"), "write", "spec/item", "1", {"n": 0}),
        (subject("spec/person:1"), "read", "spec/item", "1", {}),
    ]
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = oracle.bulk(questions)
    with materialize(scenario), library.observation_scope():
        assert decisions(backend().check_bulk_permissions(bulk_items(questions))) == expected
        assert [library.decision(*question) for question in questions] == expected


@pytest.mark.contract("SURF.bulk-raises", "SEM.caveat-runtime-error")
def test_bulk_nested_context_preserves_scalar_types(oracle_channel):
    scenario = world(
        """
        caveat flag(args map<bool>) { args.on }
        definition spec/person {}
        definition spec/item {
            relation reader: spec/person with flag
            permission read = reader
        }
        """,
        [edge(f"spec/item:1#reader@spec/person:{actor}", caveat="flag") for actor in ("1", "2")],
    )
    questions = [
        (subject("spec/person:1"), "read", "spec/item", "1", {"args": {"on": True}}),
        (subject("spec/person:2"), "read", "spec/item", "1", {"args": {"on": 1}}),
    ]
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    assert oracle.decision(*questions[0]) == ("HAS_PERMISSION", ())
    with pytest.raises(grpc.RpcError) as invalid:
        oracle.decision(*questions[1])
    assert invalid.value.code() not in {
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.UNAVAILABLE,
    }
    with materialize(scenario), library.observation_scope(), pytest.raises(CaveatUnsupportedError):
        backend().check_bulk_permissions(bulk_items(questions))
