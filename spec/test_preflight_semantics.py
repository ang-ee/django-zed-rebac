"""Preflight is comparable to SpiceDB when the proposed candidate is materialized."""

from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rebac import SubjectRef, check_new
from spec.scenarios.grammar import arrow, ref
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.scenarios.strategies import expressions
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB
from spec.test_semantics import language_runtime  # noqa: F401

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract(
        "SURF.check-new-equals-persisted",
        "SURF.check-new-arrow-conditional",
        "SEM.wildcard-under-exclusion",
        "SEM.wildcard-not-subject-set-actor",
    ),
]


def normalized(result):
    return result.result.value, tuple(sorted(set(result.conditional_on)))


def preflight_case(expression="ban", *, present=True, caveated=False):
    modifier = " with flag" if caveated else ""
    return world(
        f"""
        caveat flag(on bool) {{ on }}
        definition auth/user {{}}
        definition spec/group {{
            relation member: auth/user
            relation banned: spec/group:*{modifier}
            permission blocked = banned
        }}
        definition spec/doc {{
            relation viewer: spec/group#member
            relation ban: spec/group:*
            relation parent: spec/group
            permission direct_ban = (viewer - ban)
            permission arrow_ban = (viewer - parent->blocked)
            permission direct_required = (viewer & ban)
            permission arrow_required = (viewer & parent->blocked)
            permission grant = ban
            permission reverse = (ban & viewer)
            permission exclude = (viewer - ({expression}))
            permission require = (viewer & ({expression}))
        }}
    """,
        [
            edge("spec/doc:1#viewer@spec/group:1#member"),
            edge("spec/doc:1#parent@spec/group:10"),
            *(
                [
                    edge("spec/doc:1#ban@spec/group:*"),
                    edge("spec/group:10#banned@spec/group:*", caveat="flag" if caveated else ""),
                ]
                if present
                else []
            ),
        ],
    )


def compare_candidate(scenario, channel, permissions, contexts=(None,)):
    oracle = SpiceDB(channel)
    oracle.materialize(scenario)
    proposed = {}
    for fact in scenario.facts:
        if fact.type == "spec/doc":
            proposed.setdefault(fact.relation, []).append(
                SubjectRef.of(fact.subject.type, fact.subject.id, fact.subject.relation)
            )
    # The local candidate genuinely does not exist; only the oracle receives
    # its facts. No incoming edge or reflexive identity refers to the candidate.
    stored = replace(scenario, facts=tuple(f for f in scenario.facts if f.type != "spec/doc"))
    actor = subject("spec/group:1#member")
    with materialize(stored), library.observation_scope():
        for context in contexts:
            for permission in permissions:
                expected = oracle.decision(actor, permission, "spec/doc", "1", context)
                expected = expected[0], tuple(sorted(set(expected[1])))
                actual = normalized(
                    check_new(
                        subject=SubjectRef.of(actor.type, actor.id, actor.relation),
                        resource_type="spec/doc",
                        action=permission,
                        relationships=proposed,
                        context=context,
                    )
                )
                if permission in {"grant", "reverse"}:
                    assert actual == ("NO_PERMISSION", ())
                    assert oracle.resources(actor, permission, "spec/doc", context) == set()
                else:
                    assert actual == expected, (
                        scenario.describe(),
                        permission,
                        context,
                        actual,
                        expected,
                    )


def test_preflight_qualified_wildcard_constraints(oracle_channel):
    compare_candidate(
        preflight_case(),
        oracle_channel,
        ("direct_ban", "arrow_ban", "direct_required", "arrow_required", "grant", "reverse"),
    )


@pytest.mark.usefixtures("language_runtime")
@given(
    expression=expressions((ref("viewer"), ref("ban"), arrow("parent", "blocked"))),
    present=st.booleans(),
    caveated=st.booleans(),
)
def test_generated_preflight_constraints(oracle_channel, expression, present, caveated):
    compare_candidate(
        preflight_case(str(expression), present=present, caveated=caveated),
        oracle_channel,
        ("exclude", "require"),
        (None, {"on": True}, {"on": False}),
    )
