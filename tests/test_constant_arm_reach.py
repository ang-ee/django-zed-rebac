"""Direct preparation of fixed-target questions; no read surface uses it yet."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rebac import ObjectRef, RelationshipTuple, SubjectRef, evaluator_scope
from rebac.backends import local as local_module
from rebac.compile import read
from rebac.composition import ArmTag, TaggedComposition
from rebac.evaluator import PermissionEvaluator
from rebac.models import active_relationship_model
from rebac.testing import install_schema
from tests.testapp.models import Post

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.pg_delta]

ACTOR = SubjectRef.of("auth/user", "reader")
ROOT = ("blog/post", "read")
OWN = ("blog/post", "own")
ADMIN = ("org/role", "member", "admin")
STAFF = ("org/role", "member", "staff")
SCHEMA = """
definition auth/user {}
definition org/role {
    relation direct: auth/user
    relation includes: org/role
    permission member = direct + includes->member
    permission alias = member
}
definition blog/post {
    relation viewer: auth/user
    relation admin: org/role // rebac:const=admin
    relation same: org/role // rebac:const=admin
    relation staff: org/role // rebac:const={"target_id":"staff","filters":{"title":"public"}}
    permission read = (viewer + admin->member) & (viewer + staff->member)
    permission own = viewer + admin->member
    permission filtered = staff->member
    permission duplicate = ((admin->member + same->member) + admin->alias)
}
"""


@pytest.fixture(params=["denormalized", "registry"], autouse=True)
def storage(request, settings):
    settings.REBAC_LOCAL_BACKEND_STORAGE = request.param


@pytest.fixture
def local():
    return install_schema(SCHEMA)


def grant(id_="admin", actor=ACTOR):
    return RelationshipTuple(ObjectRef("org/role", id_), "direct", actor)


def operation(local, *, context=None, actor=ACTOR, policy=None):
    # Count the question batch on its own. The existing profile has its own
    # preparation and count contract, covered unchanged by test_actor_profiles.
    return read._Operation.begin(local, actor, "default", context, policy, use_profile=False)


def prepare(local, root=ROOT, *, fresh=False, context=None, actor=ACTOR):
    op = operation(local, context=context, actor=actor)
    with CaptureQueriesContext(connection) as captured:
        answers = read._constant_reach_answers(op, root, fresh=fresh)
    return answers, [query["sql"] for query in captured.captured_queries]


def test_probe_signature_matches_the_own_witness_and_is_kept(local):
    op = operation(local)
    own = read._constant_arm_statement(op, OWN, 0)
    target = read._constant_target_statement(op, OWN, ADMIN)
    assert isinstance(own, read._Kept) and isinstance(target, read._Kept)
    assert (target.sql, target.params, target.reads) == (own.sql, own.params, own.reads)
    assert target.reads == ("org/role",)
    assert read._constant_target_statement(op, ROOT, ADMIN) is target


def test_a_source_deadline_keeps_a_different_signature(local):
    policy = read._policy(local)
    permission = policy.schema.get_permission(*OWN)
    assert permission is not None
    arm = permission.expression.right
    tagged = TaggedComposition(
        policy.schema,
        {id(arm): ArmTag(timezone.now() + timedelta(hours=1), "source-deadline")},
        {},
    )
    op = operation(local, policy=replace(policy, tagged=tagged))
    own = read._constant_arm_statement(op, OWN, 0)
    target = read._constant_target_statement(op, OWN, ADMIN)
    assert isinstance(own, read._Kept) and isinstance(target, read._Kept)
    assert (own.sql, own.params) != (target.sql, target.params)


def test_one_batch_decides_several_questions_including_a_filtered_occurrence(local):
    local.write_relationships([grant("staff")])
    # No source post exists. A filtered constant still asks its fixed target.
    assert not Post._base_manager.exists()
    with evaluator_scope() as evaluator:
        answers, sql = prepare(local)
        repeated, again = prepare(local)
        assert evaluator.stats()["constant_witness_entries"] == 2
    assert answers == repeated == {ADMIN: False, STAFF: True}
    assert len(sql) == 1 and len(again) == 0


def test_recursive_target_is_decided_with_its_ordinary_membership(local):
    local.write_relationships(
        [
            grant("child"),
            RelationshipTuple(
                ObjectRef("org/role", "admin"), "includes", SubjectRef.of("org/role", "child")
            ),
        ]
    )
    with evaluator_scope():
        assert prepare(local, OWN)[0] == {ADMIN: True}


def test_a_target_can_grant_through_a_stored_subject_set():
    local = install_schema(
        SCHEMA.replace(
            "definition auth/user {}",
            "definition auth/user {}\ndefinition auth/group { relation member: auth/user }",
        ).replace("relation direct: auth/user", "relation direct: auth/user | auth/group#member")
    )
    local.write_relationships(
        [
            grant(actor=SubjectRef.of("auth/group", "staff", "member")),
            RelationshipTuple(ObjectRef("auth/group", "staff"), "member", ACTOR),
        ]
    )
    with evaluator_scope():
        assert prepare(local, OWN)[0] == {ADMIN: True}


def test_probes_use_the_root_operations_prepared_caveat_verdicts():
    local = install_schema(
        "caveat allowed(ok bool) { ok }\n"
        + SCHEMA.replace("relation direct: auth/user", "relation direct: auth/user with allowed")
    )
    local.write_relationships(
        [
            replace(grant(), caveat_name="allowed", caveat_context={"ok": True}),
            replace(grant("staff"), caveat_name="allowed", caveat_context={"ok": False}),
        ]
    )
    with evaluator_scope():
        op = operation(local)
        verdicts = op.verdicts(ROOT)
        assert not verdicts.empty
        with CaptureQueriesContext(connection) as captured:
            assert read._constant_reach_answers(op, ROOT) == {ADMIN: True, STAFF: False}
        assert len(captured) == 1
        assert op.verdicts(ROOT) is verdicts


def test_equal_predicates_share_one_raw_answer(local, monkeypatch):
    calls = []
    original = read._Sql

    def counted(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(read, "_Sql", counted)
    with evaluator_scope() as evaluator:
        answers, sql = prepare(local, ("blog/post", "duplicate"))
        assert evaluator.stats()["constant_witness_entries"] == 1
    assert answers == {ADMIN: False, ("org/role", "alias", "admin"): False}
    assert len(sql) == len(calls) == 1


@pytest.mark.parametrize("own_first", [False, True])
@pytest.mark.parametrize("held", [False, True])
def test_own_and_reach_consumers_share_equivalent_answers(local, own_first, held):
    if held:
        local.write_relationships([grant()])
    with evaluator_scope():
        op = operation(local)
        with CaptureQueriesContext(connection) as captured:
            if own_first:
                assert read._constant_witness(op, OWN) is held
                assert read._constant_reach_answers(op, OWN) == {ADMIN: held}
            else:
                assert read._constant_reach_answers(op, OWN) == {ADMIN: held}
                assert read._constant_witness(op, OWN) is held
    assert len(captured) == 1


def test_a_library_write_invalidates_remembered_answers(local):
    with evaluator_scope():
        assert prepare(local)[0] == {ADMIN: False, STAFF: False}
        assert len(prepare(local)[1]) == 0
        local.write_relationships([grant()])
        answers, sql = prepare(local)
        assert answers == {ADMIN: True, STAFF: False}
        assert len(sql) == 1
        local.delete_relationship(grant())
        answers, sql = prepare(local)
        assert answers == {ADMIN: False, STAFF: False}
        assert len(sql) == 1


def test_a_changed_policy_cannot_reuse_a_previous_answer(local):
    from rebac.schema import parse_zed

    local.write_relationships([grant()])
    with evaluator_scope():
        assert prepare(local, OWN)[0] == {ADMIN: True}
        local.set_schema(parse_zed(SCHEMA.replace("direct + includes->member", "nil")))
        assert prepare(local, OWN)[0] == {ADMIN: False}


@pytest.mark.parametrize("rollback", [False, True])
def test_uncommitted_writes_are_fresh_only_and_never_survive_rollback(local, rollback):
    with evaluator_scope():
        assert prepare(local, OWN)[0] == {ADMIN: False}
        with transaction.atomic():
            local.write_relationships([grant()])
            for _ in range(2):
                answers, sql = prepare(local, OWN)
                assert answers == {ADMIN: True}
                assert len(sql) == 1
            if rollback:
                transaction.set_rollback(True)
        answers, sql = prepare(local, OWN)
        assert answers == {ADMIN: not rollback}
        assert len(sql) == 1
        assert len(prepare(local, OWN)[1]) == 0


@pytest.mark.parametrize("held", [False, True])
def test_a_transaction_without_relationship_writes_keeps_fresh_answers(local, held):
    if held:
        local.write_relationships([grant()])
    with transaction.atomic(), evaluator_scope():
        answers, sql = prepare(local, OWN)
        assert answers == {ADMIN: held}
        assert len(sql) == 1
        assert prepare(local, OWN) == ({ADMIN: held}, [])


def test_expiration_elsewhere_does_not_disable_reach_retention():
    local = install_schema(
        SCHEMA + "\ndefinition other/type { relation member: auth/user with expiration }"
    )
    with evaluator_scope():
        assert prepare(local, OWN)[0] == {ADMIN: False}
        assert prepare(local, OWN) == ({ADMIN: False}, [])
        # The own witness's stricter negative rule remains unchanged.
        assert read._constant_witness(operation(local), OWN) is None


def test_explicit_freshness_redecides_and_keeps_the_new_answer(local):
    local.write_relationships([grant()])
    with evaluator_scope():
        assert prepare(local, OWN)[0] == {ADMIN: True}
        generation = local_module._relationship_generation
        active_relationship_model()._base_manager.filter(relation="direct").delete()
        assert local_module._relationship_generation == generation
        assert prepare(local, OWN) == ({ADMIN: True}, [])
        answers, sql = prepare(local, OWN, fresh=True)
        assert answers == {ADMIN: False}
        assert len(sql) == 1
        assert prepare(local, OWN) == ({ADMIN: False}, [])


def test_live_backed_targets_are_reprobed_after_model_writes():
    user = get_user_model().objects.create(username="live", is_active=True)
    local = install_schema(
        """
        definition auth/user {
            relation active: auth/user // rebac:attribute={"field":"id","filters":{"is_active":true}}
        }
        definition blog/post {
            relation viewer: auth/user
            relation person: auth/user // rebac:const="""
        + str(user.pk)
        + "\npermission read = viewer + person->active\n}"
    )
    actor = SubjectRef.of("auth/user", str(user.pk))
    question = ("auth/user", "active", str(user.pk))
    with evaluator_scope():
        for _ in range(2):
            answers, sql = prepare(local, actor=actor)
            assert answers == {question: True}
            assert len(sql) == 1
        generation = local_module._relationship_generation
        get_user_model()._base_manager.filter(pk=user.pk).update(is_active=False)
        assert local_module._relationship_generation == generation
        answers, sql = prepare(local, actor=actor)
        assert answers == {question: False}
        assert len(sql) == 1


def test_equal_shape_true_probes_still_honor_a_live_consumers_retention():
    local = install_schema(
        """
        definition auth/user {}
        definition org/role { permission member = authenticated }
        definition blog/folder {
            relation owner: auth/user // rebac:attribute={"field":"id"}
            permission member = authenticated
        }
        definition blog/post {
            relation role: org/role // rebac:const=admin
            relation folder: blog/folder // rebac:const=1
            permission read = role->member + folder->member
        }
        """
    )
    with evaluator_scope() as evaluator:
        for _ in range(2):
            answers, sql = prepare(local)
            assert answers == {("blog/folder", "member", "1"): True, ADMIN: True}
            assert len(sql) == 1
            assert evaluator.stats()["constant_witness_entries"] == 1


@pytest.mark.parametrize(("scoped", "context"), [(False, None), (True, {}), (True, {"ok": True})])
def test_without_an_evaluator_or_with_context_answers_are_unknown(local, scoped, context):
    with evaluator_scope() if scoped else nullcontext():
        answers, sql = prepare(local, context=context)
    assert answers == {ADMIN: None, STAFF: None}
    assert sql == []


def test_reach_metadata_is_bounded_and_cleared_with_the_shared_answers(local):
    evaluator = PermissionEvaluator(max_size=1)
    with evaluator_scope(evaluator):
        assert prepare(local)[0] == {ADMIN: False, STAFF: False}
        assert len(evaluator._constant_reach) == evaluator.stats()["constant_witness_entries"] == 1
        assert len(prepare(local)[1]) == 1
        evaluator.invalidate()
        assert evaluator._constant_reach == {}
        assert evaluator.stats()["constant_witness_entries"] == 0


def test_unhashable_signatures_are_decided_each_time(local):
    evaluator = PermissionEvaluator()
    calls = []

    def decide(indices):
        calls.append(indices)
        return [False]

    for _ in range(2):
        assert evaluator._constant_witness_batch(
            local, [(("unhashable", []), None)], decide, reach={0: ((1,), (1,))}
        ) == [False]
    assert calls == [[0], [0]]
    assert evaluator.stats()["constant_witness_entries"] == 0
    assert evaluator._constant_reach == {}


def test_shared_profile_keeping_checks_every_supplied_alias(monkeypatch):
    seen = []

    def uncommitted(alias):
        seen.append(alias)
        return alias == "schema"

    monkeypatch.setattr(local_module, "uncommitted_relationship_writes", uncommitted)
    assert read._profile_generations(("schema", "check", "read")) == (None, None)
    assert seen == ["check", "read", "schema"]


def test_the_switch_still_changes_no_read_or_statement(local, settings):
    local.write_relationships([grant(), grant("staff")])
    public, _private = Post._base_manager.bulk_create([Post(title="public"), Post(title="private")])
    results = []
    statements = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope(), CaptureQueriesContext(connection) as captured:
            results.append(list(Post.objects.with_actor(ACTOR).values_list("pk", flat=True)))
        statements.append([query["sql"] for query in captured.captured_queries])
    assert results == [[public.pk], [public.pk]]
    assert statements[0] == statements[1]
