"""Public regressions for the independent semantics review, including residuals."""

from time import monotonic

import grpc
import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from hypothesis import given
from hypothesis import strategies as st

from rebac import ObjectRef, SubjectRef, WildcardSubject, app_settings, backend
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import (
    BACKINGS,
    FLAG,
    REFLEXIVE,
    cross_membership,
    edge,
    membership_graph,
    subject,
    world,
)
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]


def compare_checks(scenario, oracle_channel, actors, permissions, resources, contexts=(None,)):
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for context in contexts:
            for actor in actors:
                for permission in permissions:
                    for type_, id_ in resources:
                        expected = oracle.decision(actor, permission, type_, id_, context)
                        actual = library.decision(actor, permission, type_, id_, context)
                        assert actual == expected, (
                            scenario.zed,
                            scenario.facts,
                            actor,
                            permission,
                            id_,
                            context,
                            actual,
                            expected,
                        )


@pytest.mark.slow
@pytest.mark.contract(
    "SEM.subject-set-actor-self",
    "SEM.caveat-through-hops",
    "SEM.expiration-absent",
    "SEM.caveat-pinned-precedence",
)
def test_caveated_reflexivity(oracle_channel):
    compare_checks(
        REFLEXIVE,
        oracle_channel,
        [
            subject("spec/group:1#member"),
            subject("spec/group:2#member"),
            subject("spec/group:1#view"),
        ],
        ["read", "blocked", "both", "expired", "via_view"],
        [("spec/doc", "1"), ("spec/doc", "2")],
        [None, {"on": True}, {"on": False}],
    )


@pytest.mark.slow
@pytest.mark.contract("SEM.subject-set-actor-self", "SEM.const-unfiltered", "SEM.nested-groups")
def test_backed_reflexivity_and_external_seed(oracle_channel):
    compare_checks(
        BACKINGS,
        oracle_channel,
        [
            subject(s)
            for s in (
                "spec/folder:1#member",
                "spec/folder:2#member",
                "spec/doc:1#viewer",
                "spec/folder:1",
                "spec/folder:2#parent",
            )
        ],
        ["read", "constant", "tree", "seeded"],
        [("spec/doc", "1"), ("spec/doc", "2")],
    )


@pytest.mark.contract("SEM.subject-set-actor-self")
def test_permission_reflexivity(oracle_channel):
    scenario = world(
        """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user
        relation parent: spec/group
        permission view = (member + parent->view)
    }
    definition spec/doc {
        relation grp: spec/group
        permission read = grp->view
    }
    """,
        [edge("spec/doc:1#grp@spec/group:2"), edge("spec/group:2#parent@spec/group:1")],
        [Row("spec/doc", "1")],
    )
    actor = subject("spec/group:1#view")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for type_, name in (("spec/group", "view"), ("spec/doc", "read")):
            assert (
                library.decision(actor, name, type_, "1")
                == oracle.decision(actor, name, type_, "1")
                == ("HAS_PERMISSION", ())
            )
        assert (
            library.resources(actor, "read", "spec/doc")
            == oracle.resources(actor, "read", "spec/doc")
            == {"1"}
        )
        assert actor in library.subjects("read", "spec/doc", "1", "spec/group").members


@pytest.mark.slow
@pytest.mark.contract(
    "SEM.nested-groups", "SEM.caveat-missing-conditional", "SEM.caveat-through-hops"
)
@pytest.mark.parametrize("expired", [False, True])
def test_exact_conditional_component(oracle_channel, expired):
    compare_checks(
        cross_membership(expired=expired),
        oracle_channel,
        [subject("auth/user:1"), subject("auth/user:2"), subject("spec/group:14#member")],
        ["read", "filtered", "both"],
        [("spec/doc", "1")],
        [None, {"on": True}, {"on": False}],
    )


@pytest.mark.slow
@pytest.mark.contract("SEM.nested-groups", "SEM.caveat-missing-conditional")
def test_conditional_diamond_budget(oracle_channel):
    scenario = membership_graph(22, diamond=True)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    expected = oracle.decision(actor, "member", "spec/group", "0-0")
    with materialize(scenario), library.observation_scope():
        start = monotonic()
        assert (
            library.decision(actor, "member", "spec/group", "0-0")
            == expected
            == ("CONDITIONAL_PERMISSION", ("on",))
        )
        assert monotonic() - start < 5, "44-group diamond must not enumerate its paths"


@pytest.mark.slow
@pytest.mark.contract("SEM.nested-groups", "SEM.caveat-missing-conditional")
def test_conditional_chain_stack(oracle_channel):
    # The oracle's dispatch limit is a documented divergence, not a skipped check.
    scenario = membership_graph(3000)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with pytest.raises(grpc.RpcError) as remote:
        oracle.decision(subject("auth/user:1"), "member", "spec/group", "0-0")
    assert remote.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "depth" in remote.value.details().lower()
    with materialize(scenario), library.observation_scope():
        assert library.decision(subject("auth/user:1"), "member", "spec/group", "0-0") == (
            "CONDITIONAL_PERMISSION",
            ("on",),
        )


@pytest.fixture
def initialized_runtime():
    # cel-python initializes Python's recursion limit when first evaluating a
    # caveat. Do that through the public API before Hypothesis tracks the limit.
    scenario = world(
        FLAG
        + """
    definition auth/user {}
    definition spec/doc {
        relation reader: auth/user with flag
        permission read = reader
    }
    """,
        [edge("spec/doc:1#reader@auth/user:1", caveat="flag")],
    )
    with materialize(scenario):
        library.decision(subject("auth/user:1"), "read", "spec/doc", "1", {"on": True})


@pytest.mark.slow
@pytest.mark.contract(
    "SEM.wildcard-not-subject-set-actor", "SEM.wildcard-under-exclusion", "SEM.caveat-exclusion"
)
@given(recursive=st.booleans(), caveated=st.booleans(), actor_id=st.integers(1, 3))
def test_qualified_wildcard_positions(
    oracle_channel, initialized_runtime, recursive, caveated, actor_id
):
    suffix = " with flag" if caveated else ""
    nested = " | spec/group#public" if recursive else ""
    scenario = world(
        FLAG
        + f"""
    definition auth/user {{}}
    definition spec/group {{
        relation member: auth/user
        relation public: spec/group:*{suffix}{nested}
        permission open = public
    }}
    definition spec/doc {{
        relation viewer: spec/group#member
        relation pub: spec/group:*{suffix}
        relation grp: spec/group
        relation fixed: spec/group // rebac:const=10
        permission open = pub
        permission closed = (viewer - pub)
        permission both = (viewer & pub)
        permission reverse = (pub & viewer)
        permission mixed = (pub + (viewer & pub))
        permission mixed_via = (grp->open + (viewer & grp->open))
        permission double = (viewer - (pub - viewer))
        permission via = (viewer - grp->open)
        permission fixed_deny = (viewer - fixed->open)
        permission fixed_both = (viewer & fixed->open)
        permission fixed_double = (viewer - (viewer - fixed->open))
        permission via_both = (viewer & grp->open)
    }}
    """,
        [
            edge(f"spec/doc:1#viewer@spec/group:{actor_id}#member"),
            edge("spec/doc:1#pub@spec/group:*", caveat="flag" if caveated else ""),
            edge("spec/doc:1#grp@spec/group:10"),
            edge("spec/group:10#public@spec/group:11#public")
            if recursive
            else edge("spec/group:10#public@spec/group:*", caveat="flag" if caveated else ""),
            *(
                [edge("spec/group:11#public@spec/group:*", caveat="flag" if caveated else "")]
                if recursive
                else []
            ),
        ],
        [Row("spec/doc", "1")],
        projected=[edge("spec/doc:1#fixed@spec/group:10")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject(f"spec/group:{actor_id}#member")
    with materialize(scenario), library.observation_scope():
        for context in (None, {"on": True}, {"on": False}):
            for permission in (
                "open",
                "closed",
                "both",
                "reverse",
                "mixed",
                "mixed_via",
                "double",
                "via",
                "via_both",
                "fixed_deny",
                "fixed_both",
                "fixed_double",
            ):
                actual = library.decision(actor, permission, "spec/doc", "1", context)
                expected = oracle.decision(actor, permission, "spec/doc", "1", context)
                if permission in {"open", "reverse"}:
                    assert actual == ("NO_PERMISSION", ())
                else:
                    assert actual == expected, (
                        recursive,
                        caveated,
                        actor_id,
                        permission,
                        context,
                        actual,
                        expected,
                    )
            # Enumerations are lower bounds. Spice Lookups disagree with Check for
            # qualified wildcards; use Check as the upper limit and pin our rule.
            for permission in (
                "open",
                "closed",
                "both",
                "reverse",
                "mixed",
                "mixed_via",
                "double",
                "via",
                "via_both",
                "fixed_deny",
                "fixed_both",
                "fixed_double",
            ):
                allowed = (
                    library.decision(actor, permission, "spec/doc", "1", context)[0]
                    == "HAS_PERMISSION"
                )
                local = list(
                    backend().lookup_subjects(
                        resource=ObjectRef("spec/doc", "1"),
                        action=permission,
                        subject_type="spec/group",
                        context=context,
                    )
                )
                remote_subjects = oracle.subjects(
                    permission, "spec/doc", "1", "spec/group", "member", context=context
                )
                assert (SubjectRef.of(actor.type, actor.id, actor.relation) in local) == (
                    allowed and actor in remote_subjects.members
                )
                if context is None:
                    resources = library.resources(actor, permission, "spec/doc")
                    assert resources == ({"1"} if allowed else set())
                    assert resources <= oracle.resources(actor, permission, "spec/doc")
                if allowed:
                    assert (
                        oracle.decision(actor, permission, "spec/doc", "1", context)[0]
                        == "HAS_PERMISSION"
                    )
        assert oracle.resources(actor, "open", "spec/doc") == set()
        assert actor not in oracle.subjects("open", "spec/doc", "1", "spec/group", "member").members


@pytest.mark.contract(
    "SEM.wildcard-concrete", "SEM.wildcard-not-subject-set-actor", "SEM.wildcard-under-exclusion"
)
def test_wildcard_value():
    denied = SubjectRef.of("spec/group", "1")
    value = WildcardSubject("spec/group", frozenset({denied}))
    assert value.subject_type == "spec/group"
    assert str(value) == "spec/group:* - {spec/group:1}"
    assert str(WildcardSubject("spec/group")) == "spec/group:*"
    assert value.covers(SubjectRef.of("spec/group", "2"))
    for ref in (
        denied,
        SubjectRef.of("spec/other", "2"),
        SubjectRef.of("spec/group", "2", "member"),
        SubjectRef.of("spec/group", "*"),
        SubjectRef.of("spec/group", ""),
    ):
        assert not value.covers(ref)
    for type_, excluded in (
        (denied, frozenset()),
        ("", frozenset()),
        ("a:*", frozenset()),
        ("spec/group", frozenset({SubjectRef.of("spec/group", "*")})),
        ("spec/group", frozenset({SubjectRef.of("spec/group", "1", "member")})),
        ("spec/group", frozenset({SubjectRef.of("other", "1")})),
        ("spec/group", {denied}),
    ):
        with pytest.raises(ValueError):
            WildcardSubject(type_, excluded)


@pytest.mark.contract(
    "CFG.mechanisms-unchanged-data", "COST.profile-one-statement", "SEM.nested-groups"
)
def test_absent_profile_prunes_component(oracle_channel, record_property):
    scenario = cross_membership()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:5")
    with materialize(scenario), library.observation_scope():
        with CaptureQueriesContext(connection) as captured:
            assert (
                library.resources(actor, "read", "spec/doc")
                == oracle.resources(actor, "read", "spec/doc")
                == set()
            )
        # Inspect executed public ORM statements, never compiler names or trees.
        statements = [q["sql"] for q in captured if 'FROM "spec_app_doc"' in q["sql"]]
        maximum = max(map(len, statements), default=0)
        record_property("spec.profile_sql_chars", maximum)
        if settings.SPEC_SCOPE == "request" and app_settings.REBAC_ACTOR_PROFILES:
            assert maximum < 3500, maximum


@pytest.mark.slow
@pytest.mark.contract(
    "SEM.caveat-exclusion", "SEM.caveat-intersection", "SEM.wildcard-under-exclusion"
)
def test_caveated_wildcard_algebra(oracle_channel):
    scenario = world(
        FLAG
        + """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user | spec/group#member
    }
    definition spec/doc {
        relation public: auth/user:*
        relation conditional: auth/user:* with flag
        relation blocked: auth/user | spec/group#member
        relation cblocked: auth/user with flag
        relation reader: auth/user
        relation grp: spec/group
        permission minus = (public - blocked)
        permission arrow = (public - grp->member)
        permission double = (public - (blocked - reader))
        permission cdeny = (public - cblocked)
        permission cgrant = (conditional - blocked)
        permission both = ((public - blocked) & (public - grp->member))
        permission rescued = ((public - blocked) + reader)
        permission complement = (public - (public - reader))
    }
    """,
        [
            edge("spec/doc:1#public@auth/user:*"),
            edge("spec/doc:1#conditional@auth/user:*", caveat="flag"),
            edge("spec/doc:1#blocked@auth/user:1"),
            edge("spec/doc:1#blocked@spec/group:1#member"),
            edge("spec/group:1#member@spec/group:2#member"),
            edge("spec/group:2#member@auth/user:2"),
            edge("spec/doc:1#reader@auth/user:1"),
            edge("spec/doc:1#grp@spec/group:3"),
            edge("spec/group:3#member@auth/user:3"),
            edge("spec/doc:1#cblocked@auth/user:4", caveat="flag"),
        ],
        [Row("spec/doc", "1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for context in (None, {"on": True}, {"on": False}):
            for permission in (
                "minus",
                "arrow",
                "double",
                "cdeny",
                "cgrant",
                "both",
                "rescued",
                "complement",
            ):
                for id_ in ("1", "2", "3", "4", "5"):
                    actor = subject(f"auth/user:{id_}")
                    assert library.decision(
                        actor, permission, "spec/doc", "1", context
                    ) == oracle.decision(actor, permission, "spec/doc", "1", context), (
                        permission,
                        id_,
                        context,
                    )
                    actual = set(
                        backend().accessible(
                            subject=SubjectRef.of("auth/user", id_),
                            action=permission,
                            resource_type="spec/doc",
                            context=context,
                        )
                    )
                    assert actual == oracle.resources(actor, permission, "spec/doc", context), (
                        permission,
                        id_,
                        context,
                    )
                assert library.subjects(
                    permission, "spec/doc", "1", "auth/user", context
                ) == oracle.subjects(permission, "spec/doc", "1", "auth/user", context=context), (
                    permission,
                    context,
                )


@pytest.mark.contract("SEM.wildcard-under-exclusion", "SEM.field-forward")
def test_wildcard_excludes_field_identity(oracle_channel):
    scenario = world(
        """
    definition auth/user {}
    definition spec/folder {}
    definition spec/doc {
        relation everyone: spec/folder:*
        relation fold: spec/folder // rebac:field=folder
        permission read = (everyone - fold)
    }
    """,
        [edge("spec/doc:1#everyone@spec/folder:*"), edge("spec/doc:2#everyone@spec/folder:*")],
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            Row("spec/doc", "1", folder="1"),
            Row("spec/doc", "2"),
        ],
        projected=[edge("spec/doc:1#fold@spec/folder:1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for id_ in ("1", "2"):
            assert library.subjects("read", "spec/doc", id_, "spec/folder") == oracle.subjects(
                "read", "spec/doc", id_, "spec/folder"
            )


@pytest.mark.contract("SEM.authenticated-builtin", "SEM.wildcard-not-subject-set-actor")
def test_authenticated_class_qualifications():
    scenario = world(
        "definition auth/user {}\ndefinition spec/doc { permission read = authenticated }"
    )
    actor = SubjectRef.of("spec/group", "1", "member")
    with materialize(scenario), library.observation_scope():
        values = list(
            backend().lookup_subjects(
                resource=ObjectRef("spec/doc", "1"), action="read", subject_type="spec/group"
            )
        )
        assert values == [WildcardSubject("spec/group")]
        assert not values[0].covers(actor)
        assert (
            backend()
            .check_access(resource=ObjectRef("spec/doc", "1"), action="read", subject=actor)
            .allowed
        )
