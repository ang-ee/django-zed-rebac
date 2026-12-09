"""A nullable to_field cannot erase the row's own recursive permission base (#106)."""

from contextlib import nullcontext

import pytest
from django.contrib.auth import get_user_model

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    evaluator_scope,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.testing import install_schema
from spec.app.models import CodedFolder
from spec.scenarios.review import edge, subject, world
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]

SCHEMA = """
definition auth/user {}
definition spec/role {
    relation direct: auth/user
    permission member = direct
}
definition spec/codedfolder {
    relation parent: spec/codedfolder // rebac:field=parent
    relation admin: spec/role // rebac:const=admin
    relation direct: auth/user
    relation viewer: auth/user
    relation banned: auth/user
    permission view = (admin->member + direct) + parent->view
    permission read = view + viewer
    permission blocked = banned + parent->blocked
    permission safe = read - blocked
}
"""
# pk, nullable unique target, parent target: NULL roots, NULL children, and
# non-NULL descendants. A separate denied NULL root must never match a grant
# just because its target is also NULL.
ROWS = (
    (1, None, None),
    (2, "a", None),
    (3, "b", "a"),
    (4, None, "b"),
    (5, None, None),
    (6, None, "z"),
    (7, "z", None),
)
FACTS = (
    edge("spec/role:admin#direct@auth/user:1"),
    edge("spec/codedfolder:1#direct@auth/user:2"),
    edge("spec/codedfolder:2#direct@auth/user:2"),
    edge("spec/codedfolder:6#direct@auth/user:2"),
    edge("spec/codedfolder:5#viewer@auth/user:3"),
    edge("spec/codedfolder:1#banned@auth/user:1"),
    edge("spec/codedfolder:2#banned@auth/user:1"),
    edge("spec/codedfolder:4#banned@auth/user:1"),
    edge("spec/codedfolder:6#banned@auth/user:1"),
    edge("spec/codedfolder:1#banned@auth/user:2"),
    edge("spec/codedfolder:6#banned@auth/user:2"),
)


@pytest.mark.contract("SEM.flat-self-fk-null", "SURF.embedded-same-rows")
@pytest.mark.parametrize("action", ("read", "safe"))
def test_nullable_target_preserves_own_and_inherited_grants(oracle_channel, action):
    targets = {code: pk for pk, code, _ in ROWS if code is not None}
    scenario = world(
        SCHEMA,
        FACTS,
        projected=[
            *(edge(f"spec/codedfolder:{pk}#admin@spec/role:admin") for pk, _, _ in ROWS),
            *(
                edge(f"spec/codedfolder:{pk}#parent@spec/codedfolder:{targets[parent]}")
                for pk, _, parent in ROWS
                if parent is not None
            ),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    try:
        local = install_schema(SCHEMA)
        with system_context(reason="materialize nullable-target regression"):
            for actor_id in range(1, 5):
                get_user_model().objects.create(pk=actor_id, username=f"actor-{actor_id}")
            # Explicit order puts the target before its child on every vendor.
            for pk, code, parent in sorted(ROWS, key=lambda row: row[0] == 6):
                CodedFolder.objects.create(pk=pk, code=code, parent_id=parent)
        write_relationships(
            RelationshipTuple(
                ObjectRef(fact.type, fact.id),
                fact.relation,
                SubjectRef.of(fact.subject.type, fact.subject.id),
            )
            for fact in FACTS
        )
        differences = []
        for actor_id, granted, unblocked in (
            (1, {1, 2, 3, 4, 5, 6, 7}, {5, 7}),
            (2, {1, 2, 3, 4, 6}, {2, 3, 4}),
            (3, {5}, {5}),
            (4, set(), set()),
        ):
            expected = granted if action == "read" else unblocked
            remote_actor = subject(f"auth/user:{actor_id}")
            remote = oracle.resources(remote_actor, action, "spec/codedfolder")
            assert remote == {str(pk) for pk in expected}
            assert {
                str(pk)
                for pk, _, _ in ROWS
                if oracle.check(remote_actor, action, "spec/codedfolder", str(pk))
            } == remote
            actor = SubjectRef.of("auth/user", str(actor_id))
            # Scope agreement is the regression's subject: an own witness used
            # to hide the constant-arm omission only inside an evaluator scope.
            for scoped in (False, True):
                with evaluator_scope() if scoped else nullcontext():
                    predicate = local.queryset_filter(
                        model=CodedFolder, subject=actor, action=action, using="default"
                    )
                    surfaces = {
                        "predicate": set(
                            CodedFolder._base_manager.filter(predicate).values_list("pk", flat=True)
                        ),
                        "queryset": set(
                            CodedFolder.objects.with_actor(actor)
                            .with_action(action)
                            .values_list("pk", flat=True)
                        ),
                        "checks": {
                            pk
                            for pk, _, _ in ROWS
                            if local.check_access(
                                subject=actor,
                                action=action,
                                resource=ObjectRef("spec/codedfolder", str(pk)),
                            ).allowed
                        },
                        "accessible": {
                            int(obj)
                            for obj in local.accessible(
                                subject=actor, action=action, resource_type="spec/codedfolder"
                            )
                        },
                    }
                    differences.extend(
                        (actor_id, scoped, name, actual, expected)
                        for name, actual in surfaces.items()
                        if actual != expected
                    )
        assert not differences, differences
    finally:
        reset_backend()
