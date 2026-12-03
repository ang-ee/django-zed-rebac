"""Fixed-target preparation and guarded no/yes lowering with live rechecks."""

from __future__ import annotations

import json
import random
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Subquery, Value
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rebac import ObjectRef, RelationshipTuple, SubjectRef, evaluator_scope, permission_expression
from rebac.backends import local as local_module
from rebac.compile import At, Bound, Compiler, read
from rebac.compile.predicate import _BOUND, _FALSE
from rebac.composition import ArmTag, TaggedComposition
from rebac.errors import SchemaError
from rebac.evaluator import PermissionEvaluator
from rebac.models import active_relationship_model
from rebac.testing import install_schema
from rebac.types import Consistency
from tests import mechanism_policies as policies
from tests.testapp.models import CodedFolder, Post, ScopeMessage, ScopePart, ScopeThread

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
INHERITED_SCHEMA = """
definition auth/user {}
definition org/role {
    relation direct: auth/user
    permission member = direct
}
definition scope/thread {
    relation admin: org/role // rebac:const=admin
    relation staff: org/role // rebac:const=staff
    relation viewer: auth/user
    permission fallback = viewer + staff->member
    permission read = admin->member + (fallback & authenticated)
}
definition scope/message {
    relation parent: scope/thread // rebac:field=thread
    permission read = parent->read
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
        _, answers = read._constant_witnesses(op, (), fresh=fresh, reach=root)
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
    # Warm the original key first: a tagged policy must not reuse that probe
    # or any of the original policy's mutable discovery memos.
    read._constant_arm_statement(operation(local, policy=policy), OWN, 0)
    tagged_policy = read._Policy(
        key=(*policy.key, "source-deadline"),
        snapshot=policy.snapshot,
        tagged=tagged,
        effective=policy.effective,
        program=read.CompileProgram.build(tagged.schema),
        selected_at=policy.selected_at,
        caveat_deadlines=policy.caveat_deadlines,
    )
    op = operation(local, policy=tagged_policy)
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
            assert read._constant_witnesses(op, (), reach=ROOT)[1] == {ADMIN: True, STAFF: False}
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
                assert read._constant_witnesses(op, (), reach=OWN)[1] == {ADMIN: held}
            else:
                assert read._constant_witnesses(op, (), reach=OWN)[1] == {ADMIN: held}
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
        assert prepare(local, OWN)[0] == {ADMIN: None}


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


@pytest.mark.parametrize("excluded", [False, True], ids=["grant", "exclusion"])
def test_target_expiry_keeps_stale_answers_and_a_stale_yes_loses_sibling_grants(
    settings, monkeypatch, excluded
):
    clock = {"now": timezone.now()}
    monkeypatch.setattr(timezone, "now", lambda: clock["now"])
    deadline = clock["now"] + timedelta(minutes=1)
    text = SCHEMA.replace(
        "(viewer + admin->member) & (viewer + staff->member)",
        "(viewer + admin->member) & authenticated",
    )
    if excluded:
        text = text.replace(
            "relation direct: auth/user",
            "relation direct: auth/user\nrelation blocked: auth/user with expiration",
        ).replace("direct + includes->member", "direct - blocked")
    else:
        text = text.replace(
            "relation direct: auth/user", "relation direct: auth/user with expiration"
        )
    local = install_schema("use expiration\n" + text)
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR),
            grant() if excluded else replace(grant(), expires_at=deadline),
            *([replace(grant(), relation="blocked", expires_at=deadline)] if excluded else []),
        ]
    )
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_ACTOR_PROFILES = False
    with evaluator_scope():
        condition = local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
        [pinned] = condition.children
        assert pinned.answers == {ADMIN: not excluded}
        prepared = Post._base_manager.filter(condition)
        assert set(prepared.values_list("pk", flat=True)) == ({1} if excluded else {1, 2})
        clock["now"] = deadline + timedelta(seconds=1)
        # Neither expiry nor an uncovered transaction invalidates the kept
        # Boolean. The target's expiring exclusion can make that no stale;
        # expiry of its grant makes a stale yes discard the viewer sibling.
        assert prepare(local) == ({ADMIN: not excluded}, [])
        with CaptureQueriesContext(connection) as captured:
            stale = set(prepared.values_list("pk", flat=True))
        assert len(captured) == 1
        assert pinned.answers == {ADMIN: not excluded}
        settings.REBAC_CONSTANT_ARM_REACH = False
        ordinary = set(Post.objects.with_actor(ACTOR).values_list("pk", flat=True))
        settings.REBAC_CONSTANT_ARM_REACH = True
        assert stale == ({1} if excluded else set()) and stale <= ordinary
        assert ordinary == ({1, 2} if excluded else {1})
        fresh, sql = prepare(local, fresh=True)
        assert fresh == {ADMIN: excluded} and len(sql) == 1
        assert pinned.answers == {ADMIN: not excluded}
    with evaluator_scope():
        fresh = local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
        assert fresh.children[0].answers == {ADMIN: excluded}
        assert set(Post._base_manager.filter(fresh).values_list("pk", flat=True)) == ordinary


@pytest.mark.parametrize("reach", [False, True])
@pytest.mark.parametrize("in_target", [False, True], ids=["source", "target"])
def test_invalid_constant_backing_reports_e009_when_compiled(settings, reach, in_target):
    from rebac.checks import check_field_backed_relations

    text = (
        SCHEMA.replace(
            "relation direct: auth/user",
            "relation broken: auth/user // rebac:const=1\nrelation direct: auth/user",
        ).replace("direct + includes->member", "direct + broken")
        if in_target
        else SCHEMA.replace('"title":"public"', '"missing":true')
    )
    # The target's declaring type has no model; the source's filter names no
    # column. Both remain the ordinary relation owner's error to report.
    local = install_schema(text)
    settings.REBAC_CONSTANT_ARM_REACH = reach
    settings.REBAC_ACTOR_PROFILES = False
    assert any(issue.id == "rebac.E009" for issue in check_field_backed_relations())
    with evaluator_scope():
        if reach and in_target:
            with pytest.raises(SchemaError, match=r"rebac\.E009"):
                local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
        else:
            # Discovery skips an invalid source backing; without a target
            # probe that compiles it, the failure remains at rendering.
            condition = local.queryset_filter(
                model=Post, subject=ACTOR, action="read", using="default"
            )
            with pytest.raises(SchemaError, match=r"rebac\.E009"):
                Post._base_manager.filter(condition).query.sql_with_params()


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


@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize("member", [False, True])
@pytest.mark.parametrize("action", ["read", "own"])
@pytest.mark.parametrize(
    "surface",
    [
        "queryset",
        "filter",
        "in",
        "exists",
        "subquery",
        "expression",
        "held",
        "held_many",
        "accessible",
    ],
)
def test_the_switch_preserves_rows_on_every_surface(
    local, settings, profiles, member, action, surface, monkeypatch
):
    settings.REBAC_ACTOR_PROFILES = profiles
    public, private = Post._base_manager.bulk_create([Post(title="public"), Post(title="private")])
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("blog/post", str(public.pk)), "viewer", ACTOR),
            *([grant(), grant("staff")] if member else []),
        ]
    )
    prepared = []
    original = read._Scope.__init__

    def pin(self, *args, **kwargs):
        original(self, *args, **kwargs)
        prepared.append(self)

    monkeypatch.setattr(read._Scope, "__init__", pin)
    results = []
    statements = []
    executed = []

    def capture(execute, sql, params, many, context):
        executed.append((sql, params))
        return execute(sql, params, many, context)

    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        executed.clear()
        with evaluator_scope(), connection.execute_wrapper(capture):
            if surface == "queryset":
                query = Post.objects.with_actor(ACTOR).with_action(action)
            elif surface == "filter":
                query = Post._base_manager.filter(
                    local.queryset_filter(model=Post, subject=ACTOR, action=action, using="default")
                )
            elif surface == "in":
                query = Post._base_manager.filter(
                    pk__in=Post.objects.with_actor(ACTOR).with_action(action).values("pk")
                )
            elif surface == "exists":
                query = Post._base_manager.filter(
                    Exists(
                        Post.objects.with_actor(ACTOR).with_action(action).filter(pk=OuterRef("pk"))
                    )
                )
            elif surface == "subquery":
                query = Post._base_manager.filter(
                    pk=Subquery(
                        Post.objects.with_actor(ACTOR)
                        .with_action(action)
                        .filter(pk=OuterRef("pk"))
                        .values("pk")[:1]
                    )
                )
            elif surface == "expression":
                query = Post._base_manager.annotate(
                    allowed=permission_expression(Post, action, actor=ACTOR)
                ).filter(allowed=True)
            elif surface == "held":
                result = local.held(
                    subject=ACTOR,
                    action=action,
                    resource_type="blog/post",
                    ids=[str(public.pk), str(private.pk)],
                )
            elif surface == "held_many":
                result = local.held_many(
                    subject=ACTOR,
                    actions=[action, action],
                    resource_type="blog/post",
                    ids=[str(public.pk), str(private.pk)],
                )[action]
            else:
                result = local.accessible(subject=ACTOR, action=action, resource_type="blog/post")
            if surface not in ("held", "held_many", "accessible"):
                result = query.values_list("pk", flat=True)
            results.append(sorted(map(int, result)))
        # Capture before psycopg gives iterator()'s server cursor a fresh
        # DECLARE name. Compare the unchanged SELECT and parameters themselves.
        statements.append([(sql, params) for sql, params in executed if '"testapp_post"' in sql])
    expected = [public.pk, private.pk] if action == "own" and member else [public.pk]
    assert results == [expected, expected]
    assert statements[0]
    if action == "own" or (profiles and not member):
        assert statements[0] == statements[1]
    assert prepared and all(scope.operation is None for scope in prepared)
    # A profile that proves the target false leaves the reach answer unknown,
    # preserving the ordinary statement and its existing planner bounds.
    assert any(scope.answers for scope in prepared) is (
        (member or not profiles) and not (member and action == "own")
    )


@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize("own", [True, False, None], ids=["admin", "member", "unkept-member"])
@pytest.mark.parametrize("surface", ["queryset", "accessible"])
def test_own_witness_precedes_pending_reach_questions(
    settings, monkeypatch, profiles, own, surface
):
    settings.REBAC_ACTOR_PROFILES = profiles
    text = SCHEMA.replace(
        "permission own = viewer + admin->member",
        "permission own = (viewer + admin->member) + (staff->member & same->alias)",
    )
    if own is None:
        # Expiration elsewhere makes an own negative unknown, but does not
        # prevent the fresh reach answers from being used and retained.
        text += "\ndefinition other/type { relation temp: auth/user with expiration }"
    local = install_schema(text)
    Post._base_manager.bulk_create([Post(id=1, title="public"), Post(id=2, title="private")])
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR),
            grant("other"),  # Keep the member's profile from folding every role probe.
            *([grant()] if own else []),
        ]
    )
    prepared = []
    original_scope = read._Scope.__init__
    original_probe = read._constant_target_statement

    def pin(self, *args, **kwargs):
        original_scope(self, *args, **kwargs)
        prepared.append(self)

    def probe(*args, **kwargs):
        assert own is not True, "A positive own witness must prepare no reach probe"
        return original_probe(*args, **kwargs)

    monkeypatch.setattr(read._Scope, "__init__", pin)
    monkeypatch.setattr(read, "_constant_target_statement", probe)
    executed = []

    def capture(execute, sql, params, many, context):
        # Compare Django's SQL before psycopg adds a per-iterator DECLARE name.
        # This captures every statement, including all preparation and branches.
        executed.append((sql, params))
        return execute(sql, params, many, context)

    reads = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        operation(local)  # Warm policy selection outside the measured scope.
        prepared.clear()
        mode = []
        with evaluator_scope():
            for _ in range(2):
                executed.clear()
                with connection.execute_wrapper(capture):
                    if surface == "queryset":
                        result = (
                            Post.objects.with_actor(ACTOR)
                            .with_action("own")
                            .values_list("pk", flat=True)
                        )
                    else:
                        result = local.accessible(
                            subject=ACTOR, action="own", resource_type="blog/post"
                        )
                    assert sorted(map(int, result)) == ([1, 2] if own else [1])
                mode.append(list(executed))
        reads.append(mode)
        expected = (
            {ADMIN: False, STAFF: False, ("org/role", "alias", "admin"): False}
            if enabled and own is not True
            else {}
        )
        assert prepared and all(scope.witness is own for scope in prepared)
        assert all(scope.answers == expected and scope.operation is None for scope in prepared)

    ordinary, reach = reads
    if own is True:
        assert reach == ordinary
    else:
        # The member pays one extra statement for the pending questions on
        # the first read; the next read keeps those answers without a probe.
        assert len(reach[0]) == len(ordinary[0]) + 1
        assert len(reach[1]) == len(ordinary[1])
        preparation = 1 + profiles
        assert reach[0][:preparation] == ordinary[0][:preparation]
    if surface == "queryset":
        assert list(map(len, ordinary)) == [2 + profiles, 1]
        assert list(map(len, reach)) == [2 + profiles + (own is not True), 1]


@pytest.mark.parametrize("even", [False, True])
@pytest.mark.parametrize("held", [False, True])
def test_own_batch_supplies_an_equivalent_reach_answer_only_when_needed(
    local, settings, monkeypatch, held, even
):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    if held:
        local.write_relationships([grant()])
    probes = []
    original = read._Sql

    def probe(*args, **kwargs):
        probes.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(read, "_Sql", probe)
    with evaluator_scope(), CaptureQueriesContext(connection) as captured:
        scope = read.scope_expression(
            backend=local, model=Post, action="own", actor=ACTOR, using="default"
        )
    assert scope.witness is held
    assert scope.answers == ({} if held else {ADMIN: False})
    assert len(captured) == len(probes) == 1
    op = operation(local)
    keyed = read._scope_statement(
        op, Post, OWN, witness=scope.witness, answers=scope.answers, even_exclusion_facts=even
    )
    ordinary = read._scope_statement(
        op, Post, OWN, witness=scope.witness, even_exclusion_facts=even
    )
    assert isinstance(keyed, read._Kept) and isinstance(ordinary, read._Kept)
    assert (keyed.sql, keyed.params) == (ordinary.sql, ordinary.params)
    if held:
        assert keyed is ordinary is read._constant_statement(op, OWN)
        return
    assert keyed is not ordinary
    key = (
        *op.shape,
        "scope",
        Post._meta.label_lower,
        OWN,
        True,
        (),
        None,
        ((*ADMIN, held),),
    )
    assert read._statements[key + (("even_exclusion_facts",) if even else ())] is keyed


@pytest.mark.parametrize("even", [False, True])
def test_the_pinned_map_keys_the_compiler_and_rendering_does_not_prepare(
    local, settings, monkeypatch, even
):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    handed = []
    original = read.Compiler

    def compiler(*args, **kwargs):
        compiled = original(*args, **kwargs)
        if compiled.answers:
            handed.append(compiled.answers)
        return compiled

    monkeypatch.setattr(read, "Compiler", compiler)
    with evaluator_scope():
        with CaptureQueriesContext(connection) as first:
            scope = read.scope_expression(
                backend=local, model=Post, action="read", actor=ACTOR, using="default"
            )
        with CaptureQueriesContext(connection) as second:
            again = read.scope_expression(
                backend=local, model=Post, action="read", actor=ACTOR, using="default"
            )
        assert len(first) == 1 and len(second) == 0
        assert scope.answers == again.answers == {ADMIN: False, STAFF: False}
        local.write_relationships([grant()])
        # A later write cannot change the prepared map, even on first render.
        with CaptureQueriesContext(connection) as rendering:
            query = Post._base_manager.filter(scope)
            sql = query.query.sql_with_params()
            assert query.query.sql_with_params() == sql
            embedded = Post._base_manager.filter(pk__in=query.values("pk"))
            embedded.query.sql_with_params()
            bounded = query.filter(pk__in=[1, 2, 3])
            bounded.query.sql_with_params()
        assert not rendering
        assert scope.operation is None
        assert handed and all(answers is scope.answers for answers in handed)
        op = operation(local)
        answer_key = ((*ADMIN, False), (*STAFF, False))
        for slots in (None, 4):
            key = (*op.shape, "scope", Post._meta.label_lower, ROOT, False, (), slots, answer_key)
            assert key + (("even_exclusion_facts",) if even else ()) in read._statements
        refreshed = read.scope_expression(
            backend=local, model=Post, action="read", actor=ACTOR, using="default"
        )
        assert refreshed.answers == {ADMIN: True, STAFF: False}


@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize("holds", [False, True], ids=["member", "role-holder"])
def test_inherited_witness_prunes_pending_questions(
    settings, monkeypatch, tmp_path, profiles, holds
):
    settings.REBAC_ACTOR_PROFILES = profiles
    local = install_schema(INHERITED_SCHEMA)
    ScopeThread._base_manager.bulk_create([ScopeThread(id=n) for n in (1, 2)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=n, thread_id=n) for n in (1, 2)])
    local.write_relationships(
        [
            grant("other"),  # The member's profile must leave the role predicates live.
            policies.grant("scope/thread", 1, "viewer", ACTOR),
            *([grant()] if holds else []),
        ]
    )
    original = read.CompileProgram.constant_questions

    def before(program, root, *, decided=None, even_exclusion_facts=False):
        # Reproduce 0.41.2's full discovery inside this verification run.
        # Everything after discovery, including the keeping rule, is unchanged.
        return original(program, root, even_exclusion_facts=even_exclusion_facts)

    executed = []

    def capture(execute, sql, params, many, context):
        executed.append((sql, params))
        return execute(sql, params, many, context)

    reads = []
    measurements = []
    for mode in ("off", "on-before", "on-after"):
        settings.REBAC_CONSTANT_ARM_REACH = mode != "off"
        operation(local)  # Warm policy selection outside the measured scope.
        mode_reads = []
        with monkeypatch.context() as patch, evaluator_scope():
            if mode == "on-before":
                patch.setattr(read.CompileProgram, "constant_questions", before)
            for _ in range(2):
                executed.clear()
                with connection.execute_wrapper(capture):
                    condition = local.queryset_filter(
                        model=ScopeMessage, subject=ACTOR, action="read", using="default"
                    )
                    [scope] = condition.children
                    assert scope.witness is None
                    assert scope.inherited == ((("scope/thread", "read"),) if holds else ())
                    expected = (
                        {}
                        if mode == "off"
                        else {ADMIN: holds}
                        if mode == "on-after" and holds
                        else {ADMIN: holds, STAFF: False}
                    )
                    assert scope.answers == expected
                    rows = ScopeMessage._base_manager.filter(condition).values_list("pk", flat=True)
                    assert set(rows) == ({1, 2} if holds else {1})
                mode_reads.append(list(executed))
        reads.append(mode_reads)
        measurements.append(
            {
                "mode": mode,
                "statements": list(map(len, mode_reads)),
                "sql_bytes": [sum(len(sql.encode()) for sql, _ in read_) for read_ in mode_reads],
            }
        )
    ordinary, before_read, after = reads
    assert list(map(len, ordinary)) == [2 + profiles, 1]
    assert list(map(len, before_read)) == [3 + profiles, 1]
    if holds:
        # Every issued SQL statement and its ordered parameters, not just
        # the last data statement, match off (before any cursor DECLARE name).
        assert after == ordinary
        assert before_read[0][:-2] == ordinary[0][:-1]
        assert before_read[0][-1] == ordinary[0][-1]
    else:
        assert after == before_read
        assert after[0][-1] != ordinary[0][-1]  # The retained no still lowers.
    (tmp_path / "inherited-reach-statements.json").write_text(
        json.dumps(
            {
                "vendor": connection.vendor,
                "storage": settings.REBAC_LOCAL_BACKEND_STORAGE,
                "profiles": profiles,
                "holds": holds,
                "measurements": measurements,
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


@pytest.mark.parametrize("direct_first", [False, True])
def test_inherited_pruning_keeps_a_descendant_reached_directly(settings, direct_first):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    arms = ["parent->read", "direct->fallback"]
    if direct_first:
        arms.reverse()
    local = install_schema(
        INHERITED_SCHEMA.replace(
            "permission read = parent->read",
            "relation direct: scope/thread\npermission read = " + " + ".join(arms),
        )
    )
    ScopeThread._base_manager.bulk_create([ScopeThread(id=1)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=1, thread_id=1)])
    local.write_relationships(
        [grant(), policies.grant("scope/message", 1, "direct", SubjectRef.of("scope/thread", "1"))]
    )
    with evaluator_scope():
        condition = local.queryset_filter(
            model=ScopeMessage, subject=ACTOR, action="read", using="default"
        )
        [scope] = condition.children
        assert scope.inherited == (("scope/thread", "read"),)
        assert scope.answers == {ADMIN: True, STAFF: False}
        assert list(ScopeMessage._base_manager.filter(condition).values_list("pk", flat=True)) == [
            1
        ]


def test_inherited_pruning_keeps_both_constant_arms(settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    local = install_schema(
        INHERITED_SCHEMA.replace(
            "relation staff: org/role // rebac:const=staff",
            "relation staff: org/role // rebac:const=staff\n"
            "relation audit: org/role // rebac:const=audit",
        ).replace(
            "permission read = admin->member + (fallback & authenticated)",
            "permission read = (admin->member + audit->member) + (fallback & authenticated)",
        )
    )
    ScopeThread._base_manager.bulk_create([ScopeThread(id=n) for n in (1, 2)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=n, thread_id=n) for n in (1, 2)])
    local.write_relationships([grant()])  # Only admin holds; audit must still be asked.
    operation(local)
    with evaluator_scope(), CaptureQueriesContext(connection) as captured:
        condition = local.queryset_filter(
            model=ScopeMessage, subject=ACTOR, action="read", using="default"
        )
        [scope] = condition.children
        assert scope.inherited == (("scope/thread", "read"),)
        assert scope.answers == {ADMIN: True, ("org/role", "member", "audit"): False}
        assert set(ScopeMessage._base_manager.filter(condition).values_list("pk", flat=True)) == {
            1,
            2,
        }
    assert len(captured) == 2  # Both answers reuse the witness batch, then data.


def test_inherited_pruning_walks_the_constant_arms_target(settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    local = install_schema(
        INHERITED_SCHEMA.replace(
            "relation admin: org/role // rebac:const=admin",
            "relation admin: blog/post // rebac:const=1",
        ).replace("permission read = admin->member", "permission read = admin->read")
        + """
        definition blog/post {
            relation nested: org/role // rebac:const=admin
            relation viewer: auth/user
            permission read = nested->member + viewer
        }
        """
    )
    Post._base_manager.bulk_create([Post(id=1, title="fixed")])
    ScopeThread._base_manager.bulk_create([ScopeThread(id=1)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=1, thread_id=1)])
    local.write_relationships([grant()])
    operation(local)
    with evaluator_scope(), CaptureQueriesContext(connection) as captured:
        condition = local.queryset_filter(
            model=ScopeMessage, subject=ACTOR, action="read", using="default"
        )
        [scope] = condition.children
        assert scope.inherited == (("scope/thread", "read"),)
        assert scope.answers == {("blog/post", "read", "1"): True, ADMIN: True}
        assert list(ScopeMessage._base_manager.filter(condition).values_list("pk", flat=True)) == [
            1
        ]
    assert len(captured) == 3  # Witness, retained target question, data.


def test_empty_inherited_discovery_pins_no_answers_and_issues_no_batch(settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = False
    # A tagged bare constant reference has a live deadline to witness, but
    # no reach-arrow question of its own. Its omitted fallback has one.
    local = install_schema(
        INHERITED_SCHEMA.replace(
            "relation admin: org/role // rebac:const=admin",
            "relation admin: auth/user // rebac:const=reader",
        ).replace("permission read = admin->member", "permission read = admin")
    )
    ScopeThread._base_manager.bulk_create([ScopeThread(id=1)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=1, thread_id=1)])
    root, parent = ("scope/message", "read"), ("scope/thread", "read")
    policy = read._policy(local)
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    deadline = now + timedelta(hours=1)
    arm = policy.schema.get_permission(*parent).expression.left
    tagged = TaggedComposition(policy.schema, {id(arm): ArmTag(deadline, "temporary-reader")}, {})
    policy = replace(
        policy,
        key=(*policy.key, "temporary-reader"),
        tagged=tagged,
        program=read.CompileProgram.build(policy.schema, tagged=tagged),
        selected_at=now,
        caveat_deadlines=(deadline,),
        constant_arms={},
        inherited={},
        true_unions={},
    )
    monkeypatch.setattr(read, "_policy", lambda backend: policy)
    op = operation(local)
    program = op.policy.program
    decided = {parent: op.compiler(op.verdicts(root)).constant_arms(parent)}
    # Exercise both memo orders and the conservative empty-arms fallback.
    assert program.constant_questions(root) == (STAFF,)
    assert program.constant_questions(root, decided=decided) == ()
    assert program.constant_questions(root) == (STAFF,)
    assert program.constant_questions(root, decided={parent: ()}) == (STAFF,)
    assert program.constant_questions(root, decided=decided) == ()

    def unexpected(*args, **kwargs):
        pytest.fail("empty discovery must prepare no reach probe")

    monkeypatch.setattr(read, "_constant_target_statement", unexpected)
    executed = []

    def capture(execute, sql, params, many, context):
        executed.append((sql, params))
        return execute(sql, params, many, context)

    reads = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        operation(local)
        executed.clear()
        with evaluator_scope(), connection.execute_wrapper(capture):
            condition = local.queryset_filter(
                model=ScopeMessage, subject=ACTOR, action="read", using="default"
            )
            [scope] = condition.children
            assert scope.inherited == (parent,)
            assert scope.answers == {}
            assert list(
                ScopeMessage._base_manager.filter(condition).values_list("pk", flat=True)
            ) == [1]
        reads.append(list(executed))
    assert len(reads[0]) == len(reads[1]) == 2
    assert reads[0] == reads[1]


def test_positive_answers_prune_only_when_carried_as_inherited_choices(settings):
    settings.REBAC_ACTOR_PROFILES = False
    local = install_schema(INHERITED_SCHEMA)
    local.write_relationships([grant()])
    root, parent = ("scope/message", "read"), ("scope/thread", "read")
    with evaluator_scope():
        # A caller that does not install inherited choices must keep the full
        # walk, even when another supplied key has a positive witness.
        witnesses, answers = read._constant_witnesses(operation(local), (root, parent), reach=root)
    assert witnesses == (None, True)
    assert answers == {ADMIN: True, STAFF: False}


def test_unknown_inherited_witness_keeps_the_complete_question_walk(settings):
    settings.REBAC_ACTOR_PROFILES = False
    local = install_schema(
        INHERITED_SCHEMA + "\ndefinition other/type { relation temp: auth/user with expiration }"
    )
    root, parent = ("scope/message", "read"), ("scope/thread", "read")
    with evaluator_scope():
        # Expiration elsewhere makes the negative witness unusable under its
        # keeping rule. The second batch can still supply fresh reach answers.
        witnesses, answers = read._constant_witnesses(
            operation(local), (root, parent), inherited=True, reach=root
        )
    assert witnesses == (None, None)
    assert answers == {ADMIN: False, STAFF: False}


def test_kept_statements_share_exactly_the_shape_and_answer_map(local, settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    actors = [SubjectRef.of("auth/user", name) for name in ("one", "two", "three")]
    local.write_relationships([grant(actor=actors[0])])
    with evaluator_scope():
        scopes = [
            read.scope_expression(
                backend=local, model=Post, action="read", actor=actor, using="default"
            )
            for actor in actors
        ]
        operations = [operation(local, actor=actor) for actor in actors]
        assert operations[0].shape == operations[1].shape == operations[2].shape
        statements = [
            read._scope_statement(op, Post, ROOT, answers=scope.answers)
            for op, scope in zip(operations, scopes, strict=True)
        ]
    assert scopes[0].answers != scopes[1].answers == scopes[2].answers
    assert statements[0] is not statements[1]
    assert statements[1] is statements[2]
    assert all(isinstance(statement, read._Kept) for statement in statements)
    assert statements[0].sql != statements[1].sql


@pytest.mark.parametrize("even", [False, True])
def test_unknown_answers_and_switch_off_keep_the_original_key(local, settings, monkeypatch, even):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    op = operation(local)
    ordinary = read._scope_statement(op, Post, ROOT, even_exclusion_facts=even)
    settings.REBAC_CONSTANT_ARM_REACH = True

    # Without an evaluator nothing is discovered and the map stays empty.
    def unexpected(*args, **kwargs):
        pytest.fail("reach preparation was not eligible")

    monkeypatch.setattr(read.CompileProgram, "constant_questions", unexpected)
    scope = read.scope_expression(
        backend=local, model=Post, action="read", actor=ACTOR, using="default"
    )
    assert scope.answers == {}
    assert (
        read._scope_statement(op, Post, ROOT, answers=scope.answers, even_exclusion_facts=even)
        is ordinary
    )
    key = (*op.shape, "scope", Post._meta.label_lower, ROOT, False, (), None)
    assert read._statements[key + (("even_exclusion_facts",) if even else ())] is ordinary
    settings.REBAC_CONSTANT_ARM_REACH = False
    with evaluator_scope():
        disabled = read.scope_expression(
            backend=local, model=Post, action="read", actor=ACTOR, using="default"
        )
        assert disabled.answers == {}
        assert (
            read._scope_statement(
                operation(local), Post, ROOT, answers=disabled.answers, even_exclusion_facts=even
            )
            is ordinary
        )
    unknown = read._Scope(
        local,
        Post,
        "read",
        ACTOR,
        "default",
        op.policy,
        op.verdicts(ROOT),
        answers={ADMIN: None},
        even_exclusion_facts=even,
    )
    assert unknown.answers == {}
    assert (
        read._scope_statement(op, Post, ROOT, answers=unknown.answers, even_exclusion_facts=even)
        is ordinary
    )


def test_accessible_prepares_with_its_operation_and_freshness(local, settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    local.write_relationships([grant(), grant("staff")])
    [post] = Post._base_manager.bulk_create([Post(title="public")])
    preparations = []
    original = read._constant_witnesses

    def prepare_branch(op, keys, **kwargs):
        result = original(op, keys, **kwargs)
        preparations.append((op, kwargs, result[1]))
        return result

    monkeypatch.setattr(read, "_constant_witnesses", prepare_branch)
    with evaluator_scope():
        assert list(local.accessible(subject=ACTOR, action="read", resource_type="blog/post")) == [
            str(post.pk)
        ]
        generation = local_module._relationship_generation
        active_relationship_model()._base_manager.filter(relation="direct").delete()
        assert generation == local_module._relationship_generation
        assert (
            list(
                local.accessible(
                    subject=ACTOR,
                    action="read",
                    resource_type="blog/post",
                    consistency=Consistency.FULLY_CONSISTENT,
                )
            )
            == []
        )
    assert len(preparations) == 2
    assert preparations[0][1] == {"fresh": False, "reach": ROOT, "even_exclusion_facts": False}
    assert preparations[1][1] == {"fresh": True, "reach": ROOT, "even_exclusion_facts": False}
    assert preparations[0][2] == {ADMIN: True, STAFF: True}
    assert preparations[1][2] == {ADMIN: False, STAFF: False}


@pytest.mark.parametrize("remember_reach", [False, True])
def test_cached_own_gate_skips_fresh_and_remembered_reach_questions(
    local, settings, monkeypatch, remember_reach
):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    from rebac.schema import parse_zed

    local.set_schema(
        parse_zed(
            SCHEMA.replace(
                "permission own = viewer + admin->member",
                "permission own = (viewer + admin->member) + staff->member",
            )
        )
    )
    local.write_relationships([grant()])

    def unexpected_probe(*args, **kwargs):
        pytest.fail("A positive own witness must not prepare a reach probe")

    with evaluator_scope():
        if remember_reach:
            assert prepare(local, OWN)[0] == {ADMIN: True, STAFF: False}
        assert read._constant_witness(operation(local), OWN) is True
        monkeypatch.setattr(read, "_constant_target_statement", unexpected_probe)
        with CaptureQueriesContext(connection) as captured:
            scope = read.scope_expression(
                backend=local, model=Post, action="own", actor=ACTOR, using="default"
            )
        assert not captured
        assert scope.witness is True
        assert scope.answers == {}


@pytest.mark.parametrize(
    "generate",
    [policies.application_shaped, policies.subtracting_constants],
    ids=["application", "subtracting"],
)
@pytest.mark.parametrize("seed", policies.seeds(12, fast=2))
@pytest.mark.parametrize("actor", [policies.MEMBER, policies.ADMIN], ids=["member", "admin"])
@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize(
    "model",
    # The part's read reaches through two arrows; on SQLite 3.54 its statements
    # alone take most of the default timeout, so it runs in the slow tier.
    [ScopeThread, ScopeMessage, pytest.param(ScopePart, marks=pytest.mark.slow)],
    ids=["thread", "message", "part"],
)
def test_forced_reach_answers_are_subsets(
    generate, seed, actor, profiles, model, settings, monkeypatch, request
):
    settings.REBAC_ACTOR_PROFILES = profiles
    schema, tuples, labels = generate(seed)
    local = install_schema(schema)
    ScopeThread._base_manager.bulk_create([ScopeThread(id=n, label=labels[n]) for n in (1, 2)])
    ScopeMessage._base_manager.bulk_create(
        [
            ScopeMessage(id=1, thread_id=1),
            ScopeMessage(id=2, thread_id=1),
            ScopeMessage(id=3, thread_id=2),
        ]
    )
    ScopePart._base_manager.bulk_create(
        [ScopePart(id=n, message_id=n, fragment_id=n) for n in (1, 2, 3)]
    )
    if tuples:
        local.write_relationships(tuples)
    root = (model._meta.rebac_resource_type, "read")
    settings.REBAC_CONSTANT_ARM_REACH = False
    with evaluator_scope():
        ordinary = model._base_manager.filter(
            local.queryset_filter(model=model, subject=actor, action="read", using="default")
        )
        expected = set(ordinary.values_list("pk", flat=True))
        assert ordinary.count() == len(expected)
        ordinary_sql = ordinary.query.sql_with_params()
    with evaluator_scope():
        op = read._Operation.begin(local, actor, "default")
        _, prepared = read._constant_witnesses(op, (), reach=root)
        actual = {question: answer for question, answer in prepared.items() if answer is not None}
    questions = sorted(actual)
    # The default suite forces the true answers, all no, all yes and one random
    # subset; the slow tier adds every single flip and two more subsets. Each
    # variant compiles and reads again, which the in-place id sets of
    # SQLite 3.54 make several times slower.
    thorough = request.node.get_closest_marker("slow") is not None
    variants = [
        ("true", actual),
        ("all-no", dict.fromkeys(questions, False)),
        ("all-yes", dict.fromkeys(questions, True)),
    ]
    if thorough:
        variants += [
            (f"flip-{question}", {**actual, question: not actual[question]})
            for question in questions
        ]
    rng = random.Random(seed)
    for index in range(3 if thorough else 1):
        chosen = rng.sample(questions, rng.randrange(len(questions) + 1))
        variants.append(
            (f"subset-{index}", {question: rng.choice([False, True]) for question in chosen})
        )
    original = read._constant_witnesses
    settings.REBAC_CONSTANT_ARM_REACH = True
    for name, forced in variants:

        def prepare_forced(*args, _forced=forced, **kwargs):
            witnesses, answers = original(*args, **kwargs)
            assert kwargs.get("reach") == root
            assert set(_forced) <= set(answers)
            return witnesses, _forced

        with monkeypatch.context() as patch, evaluator_scope():
            patch.setattr(read, "_constant_witnesses", prepare_forced)
            condition = local.queryset_filter(
                model=model, subject=actor, action="read", using="default"
            )
            [pinned] = condition.children
            assert isinstance(pinned, read._Scope) and pinned.answers == forced
            rows = model._base_manager.filter(condition)
            found = set(rows.values_list("pk", flat=True))
            bounded = rows.filter(pk__in=[1, 3])
            selected = set(bounded.values_list("pk", flat=True))
            context = (generate.__name__, seed, actor, model.__name__, name, forced)
            assert found <= expected, context
            assert selected <= expected & {1, 3}, context
            assert rows.count() == len(found) <= len(expected), context
            assert bounded.count() == len(selected) <= len(expected & {1, 3}), context
            if name == "true":
                assert found == expected, context
                assert selected == expected & {1, 3}, context
                if (
                    generate is policies.subtracting_constants
                    and seed == 0
                    and actor == policies.ADMIN
                    and model is ScopeThread
                    and not profiles
                ):
                    # This generated equality case must exercise yes, not
                    # pass merely because no already shortened its statement.
                    op = read._Operation.begin(local, actor, "default")
                    negative_only = read._scope_statement(
                        op,
                        model,
                        root,
                        witness=pinned.witness,
                        inherited=pinned.inherited,
                        answers={
                            question: answer for question, answer in forced.items() if not answer
                        },
                    )
                    selected_statement = read._scope_statement(
                        op,
                        model,
                        root,
                        witness=pinned.witness,
                        inherited=pinned.inherited,
                        answers=forced,
                    )
                    assert isinstance(negative_only, read._Kept)
                    assert isinstance(selected_statement, read._Kept)
                    assert selected_statement.sql != negative_only.sql, context
                    assert rows.query.sql_with_params() != ordinary_sql, context


def test_no_does_not_lower_a_bare_constant_reference(settings, monkeypatch):
    schema = SCHEMA.replace(
        "relation direct: auth/user", "relation direct: auth/user | org/role"
    ).replace(
        "(viewer + admin->member) & (viewer + staff->member)",
        "(admin + admin->direct) & authenticated",
    )
    local = install_schema(schema)
    actor = SubjectRef.of("org/role", "admin")
    local.write_relationships([grant(actor=actor)])
    Post._base_manager.bulk_create([Post(id=n, title=str(n)) for n in (1, 2)])
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_ACTOR_PROFILES = False
    original = read._constant_witnesses
    question = ("org/role", "direct", "admin")

    def forced(*args, **kwargs):
        witnesses, answers = original(*args, **kwargs)
        assert answers == {question: True}
        return witnesses, {question: False}

    monkeypatch.setattr(read, "_constant_witnesses", forced)
    with evaluator_scope():
        assert set(Post.objects.with_actor(actor).values_list("pk", flat=True)) == {1, 2}


@pytest.mark.parametrize("double", [False, True], ids=["single", "double"])
def test_excluded_occurrences_are_not_lowered_even_under_double_subtraction(
    settings, monkeypatch, double
):
    from rebac.schema import parse_zed

    expression = "(viewer + admin->member) - " + (
        "(viewer - admin->member)" if double else "admin->member"
    )
    schema = parse_zed(
        SCHEMA.replace("(viewer + admin->member) & (viewer + staff->member)", expression)
    )
    calls = []
    original = Compiler._const_relation

    def placed(self, resolved, at, bound, visits, target, depth_possible):
        result = original(self, resolved, at, bound, visits, target, depth_possible)
        if self.answers and resolved.target_id == "admin" and target == "member":
            calls.append((bound, self._negated, result is _FALSE or result is _BOUND))
        return result

    monkeypatch.setattr(Compiler, "_const_relation", placed)
    compiler = Compiler(schema, ACTOR, "default", answers={ADMIN: False})
    compiler.holds(ROOT, read._model_at(Post))
    assert any(
        bound is Bound.LOWER and negated == 0 and lowered for bound, negated, lowered in calls
    )
    excluded = [(bound, negated, lowered) for bound, negated, lowered in calls if negated]
    assert excluded
    assert all(not lowered for _bound, _negated, lowered in excluded), calls
    if double:
        assert any(bound is Bound.LOWER for bound, _negated, _lowered in excluded), calls
    else:
        assert all(bound is Bound.UPPER for bound, _negated, _lowered in excluded), calls


@pytest.mark.parametrize("excluded", [False, True], ids=["granting", "excluded"])
@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
@pytest.mark.parametrize("outside", [False, True], ids=["library", "outside-library"])
def test_a_pinned_no_stays_stale_after_a_role_grant(
    settings, monkeypatch, excluded, rollback, outside
):
    expression = (
        "(viewer + admin->member) - admin->member"
        if excluded
        else "(viewer + admin->member) & authenticated"
    )
    local = install_schema(
        SCHEMA.replace("(viewer + admin->member) & (viewer + staff->member)", expression).replace(
            "relation direct: auth/user", "relation staged: auth/user\nrelation direct: auth/user"
        )
    )
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR),
            *([replace(grant(), relation="staged")] if outside else []),
        ]
    )
    with evaluator_scope():
        condition = local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
        [pinned] = condition.children
        assert pinned.answers == {ADMIN: False}
        prepared = Post._base_manager.filter(condition)
        with transaction.atomic():
            if outside:
                generation = local_module._relationship_generation
                assert (
                    active_relationship_model()
                    ._base_manager.filter(relation="staged")
                    .update(relation="direct")
                    == 1
                )
                assert local_module._relationship_generation == generation
            else:
                local.write_relationships([grant()])

            def no_probe(*args, **kwargs):
                pytest.fail("a prepared scope must not re-decide its stale answer")

            with monkeypatch.context() as patch, CaptureQueriesContext(connection) as captured:
                patch.setattr(read, "_constant_target_statement", no_probe)
                stale = set(prepared.values_list("pk", flat=True))
            assert len(captured) == 1
            assert pinned.answers == {ADMIN: False}
            fresh = local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
            assert fresh.children[0].answers == {ADMIN: not outside}
            settings.REBAC_CONSTANT_ARM_REACH = False
            ordinary = set(Post.objects.with_actor(ACTOR).values_list("pk", flat=True))
            settings.REBAC_CONSTANT_ARM_REACH = True
            assert stale <= ordinary
            if excluded:
                assert stale == ordinary == set()
            else:
                assert stale == {1} and ordinary == {1, 2}
            if rollback:
                transaction.set_rollback(True)
        assert pinned.answers == {ADMIN: False}
        after = set(prepared.values_list("pk", flat=True))
        assert after == ({1} if rollback or not excluded else set())
    # A fresh evaluator after the transaction sees the committed grant, or
    # its rollback, even when the writer never invalidated the old evaluator.
    with evaluator_scope():
        fresh = local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
        assert fresh.children[0].answers == {ADMIN: not rollback}
        expected = {1} if rollback else set() if excluded else {1, 2}
        assert set(Post._base_manager.filter(fresh).values_list("pk", flat=True)) == expected


@pytest.mark.parametrize("tagged", [False, True])
def test_no_reaches_recursive_interiors_and_tagged_constants(settings, monkeypatch, tagged):
    schema_text = SCHEMA.replace(
        "permission read = (viewer + admin->member) & (viewer + staff->member)",
        "relation parent: blog/post\npermission walk = (viewer + admin->member) + parent->walk\npermission read = parent->walk",
    )
    local = install_schema(schema_text)
    Post._base_manager.bulk_create([Post(id=n, title=str(n)) for n in (1, 2, 3)])
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("blog/post", "1"), "parent", SubjectRef.of("blog/post", "2")
            ),
            RelationshipTuple(
                ObjectRef("blog/post", "2"), "parent", SubjectRef.of("blog/post", "3")
            ),
            RelationshipTuple(ObjectRef("blog/post", "3"), "viewer", ACTOR),
        ]
    )
    schema = read._policy(local).schema
    arrow = schema.get_permission("blog/post", "walk").expression.left.right
    composition = TaggedComposition(
        schema,
        {id(arrow): ArmTag(timezone.now() + timedelta(hours=1), "grant")} if tagged else {},
        {},
    )
    applied = []
    original = Compiler._const_relation

    def placed(self, resolved, at, bound, visits, target, depth_possible):
        result = original(self, resolved, at, bound, visits, target, depth_possible)
        if self.answers and target == "member" and (result is _FALSE or result is _BOUND):
            applied.append((bound, self._negated, bool(visits)))
        return result

    monkeypatch.setattr(Compiler, "_const_relation", placed)
    results = []
    for answers in ({}, {ADMIN: False}):
        compiler = Compiler(schema, ACTOR, "default", tagged=composition, answers=answers)
        predicate = compiler.holds(ROOT, read._model_at(Post))
        query = compiler.statement(Post._base_manager.filter(predicate))
        results.append(set(query.values_list("pk", flat=True)))
    assert results == [{1, 2}, {1, 2}]
    assert applied and all(
        bound is Bound.LOWER and not negated and visits for bound, negated, visits in applied
    )


def test_a_representative_nested_no_shortens_sql(settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = False
    schema, tuples, labels = policies.subtracting_constants(0)
    local = install_schema(schema)
    ScopeThread._base_manager.bulk_create([ScopeThread(id=n, label=labels[n]) for n in (1, 2)])
    local.write_relationships(tuples)
    question = ("scope/role", "member", "admin")
    applied = []
    original = Compiler._const_relation

    def placed(self, resolved, at, bound, visits, target, depth_possible):
        result = original(self, resolved, at, bound, visits, target, depth_possible)
        if (
            self.answers.get(question) is False
            and target == "member"
            and resolved.target_id == "admin"
            and bound is Bound.LOWER
            and not self._negated
        ):
            applied.append(result is _FALSE or result is _BOUND)
        return result

    monkeypatch.setattr(Compiler, "_const_relation", placed)
    statements = []
    results = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            rows = (
                ScopeThread.objects.with_actor(policies.MEMBER)
                .scoped()
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            statements.append(rows.query.sql_with_params()[0])
            results.append(list(rows))
    before, after = map(len, statements)
    assert applied and all(applied)
    assert results[0] == results[1]
    assert after < before
    if connection.vendor != "postgresql":
        assert "(SELECT FALSE)" not in statements[1]


@pytest.mark.postgresql
@pytest.mark.parametrize("profiles", [False, True])
def test_postgresql_compile_time_false_stays_unknown_and_keeps_ordinary_sql(
    settings, monkeypatch, profiles
):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL's planner bound")
    local = install_schema(SCHEMA.replace("direct + includes->member", "nil"))
    settings.REBAC_ACTOR_PROFILES = profiles
    Post._base_manager.bulk_create([Post(id=1, title="public"), Post(id=2, title="private")])
    local.write_relationships([RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR)])

    def unexpected(*args, **kwargs):
        pytest.fail("a compile-time false should need no database probe")

    monkeypatch.setattr(read, "_probe_root", unexpected)
    statements = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            condition = local.queryset_filter(
                model=Post, subject=ACTOR, action="read", using="default"
            )
            assert condition.children[0].answers == {}
            rows = Post._base_manager.filter(condition).values_list("pk", flat=True)
            assert list(rows) == [1]
            statements.append(rows.query.sql_with_params())
            if enabled:
                assert prepare(local)[0] == {ADMIN: None, STAFF: None}
    assert statements[0] == statements[1]
    assert "(SELECT FALSE)" not in statements[1][0]


@pytest.mark.postgresql
@pytest.mark.parametrize("binding", ["client", "server"])
@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize(
    "actor", [policies.MEMBER, policies.group("team")], ids=["member", "subject-set"]
)
def test_postgresql_no_keeps_one_bound_and_no_target_closure(
    settings, monkeypatch, binding, profiles, actor
):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL's planner bound and parameter bindings")
    settings.REBAC_ACTOR_PROFILES = profiles
    settings.REBAC_CONSTANT_ARM_REACH = True
    # Both bindings run in the same selected test command. Only this test's
    # connection is reopened; migrations have already run, and the original
    # options are restored before pytest-django's cleanup.
    with monkeypatch.context() as patch:
        patch.setitem(
            connection.settings_dict,
            "OPTIONS",
            {
                **connection.settings_dict["OPTIONS"],
                "server_side_binding": binding == "server",
                "prepare_threshold": 0 if binding == "server" else None,
            },
        )
        connection.close()
        try:
            local = install_schema("""
                definition auth/user {}
                definition auth/group { relation member: auth/user }
                definition scope/role {
                    relation direct: auth/user | auth/group#member
                    relation includes: scope/role
                    permission member = direct + includes->member
                }
                definition scope/thread {
                    relation admin: scope/role // rebac:const=admin
                    relation staff: scope/role // rebac:const={"target_id":"staff","filters":{"label":"staff"}}
                    relation reader: auth/user | auth/group#member
                    permission roles = (admin->member + staff->member) & authenticated
                    permission read = reader + roles
                }
                definition scope/message {
                    relation thread: scope/thread // rebac:field=thread
                    permission read = thread->read
                    permission roles = thread->roles
                }
            """)
            ScopeThread._base_manager.bulk_create([ScopeThread(id=1), ScopeThread(id=2)])
            ScopeMessage._base_manager.bulk_create(
                [ScopeMessage(id=n, thread_id=n) for n in (1, 2)]
            )
            local.write_relationships(
                [
                    policies.grant("scope/thread", 1, "reader", actor),
                    # A profile knows this relation, so it cannot remove either
                    # fixed role before reach asks about the actual role ids.
                    policies.grant("scope/role", "unrelated", "direct", actor),
                ]
            )
            with evaluator_scope():
                condition = local.queryset_filter(
                    model=ScopeMessage, subject=actor, action="read", using="default"
                )
                [pinned] = condition.children
                expected = {("scope/role", "member", name): False for name in ("admin", "staff")}
                assert pinned.answers == expected
                rows = (
                    ScopeMessage._base_manager.filter(condition)
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                sql, params = rows.query.sql_with_params()
                assert list(rows) == [1]
                assert sql.count("(SELECT FALSE)") == 1
                assert "scope/role" not in params and "includes" not in params
                op = read._Operation.begin(local, actor, "default")
                for question in expected:
                    probe = read._constant_target_statement(op, ("scope/message", "read"), question)
                    assert isinstance(probe, read._Kept)
                    assert "includes" in probe.params
                    assert "(SELECT FALSE)" not in probe.sql
                # A target of bounds alone propagates its one bound through
                # the field relation, without an empty thread id set.
                roles = local.queryset_filter(
                    model=ScopeMessage, subject=actor, action="roles", using="default"
                )
                empty = ScopeMessage._base_manager.filter(roles).values_list("pk", flat=True)
                empty_sql, empty_params = empty.query.sql_with_params()
                assert list(empty) == []
                assert empty_sql.count("(SELECT FALSE)") == 1
                assert ScopeThread._meta.db_table not in empty_sql
                assert "scope/role" not in empty_params
                # No bound on one object, at the upper bound, or anywhere
                # inside an excluded context (including LOWER there).
                compiler = op.compiler(op.verdicts(("scope/thread", "roles")), answers=expected)
                assert (
                    compiler.holds(
                        ("scope/thread", "roles"), At("scope/thread", Value("1"), None, False)
                    )
                    is _FALSE
                )
                for bound, negated in ((Bound.UPPER, 0), (Bound.LOWER, 1)):
                    compiler = op.compiler(op.verdicts(("scope/thread", "roles")), answers=expected)
                    compiler._negated = negated
                    predicate = compiler.holds(
                        ("scope/thread", "roles"), read._model_at(ScopeThread), bound
                    )
                    query = compiler.statement(ScopeThread._base_manager.filter(predicate))
                    guarded_sql, _ = query.query.sql_with_params()
                    assert "(SELECT FALSE)" not in guarded_sql
        finally:
            connection.close()


@pytest.mark.parametrize("bound", [Bound.LOWER, Bound.UPPER])
@pytest.mark.parametrize(
    ("expression", "selected"),
    [
        ("(admin->member & y) + x", None),
        ("alias + x", "admin->member"),
        ("backup->member + admin->member + x", "backup->member"),
        ("(admin->member + x) & y", "admin->member & y"),
        ("(admin->member + x) - y", "admin->member - y"),
        ("y - (admin->member + x)", None),
        ("y - (y - (admin->member + x))", None),
        ("(admin->member + x) + (authenticated & authenticated)", None),
        ("staff->member + x", None),
        ("caveated->member + x", None),
    ],
    ids=[
        "intersection-arm",
        "alias",
        "deterministic",
        "intersection",
        "exclusion",
        "excluded",
        "double",
        "true",
        "filtered",
        "caveated",
    ],
)
def test_yes_selects_only_a_qualifying_union_disjunct(expression, selected, bound):
    from rebac.schema import parse_zed

    text = ("caveat enabled(ok bool) { ok }\n" + SCHEMA).replace(
        "    permission read = (viewer + admin->member) & (viewer + staff->member)",
        "    relation x: auth/user\n    relation y: auth/user\n"
        "    relation backup: org/role // rebac:const=staff\n"
        "    relation caveated: org/role with enabled // rebac:const=admin\n"
        "    permission alias = admin->member + y\n    permission read = " + expression,
    )
    # Backed source caveats are rejected by schema validation. The predicate
    # guard also declines them if supplied such an AST directly.
    schema = parse_zed(text)
    queries = []
    sizes = []
    for answers in ({}, {ADMIN: True, STAFF: True}):
        compiler = Compiler(schema, ACTOR, "default", answers=answers)
        condition = compiler.holds(ROOT, read._model_at(Post), bound)
        queries.append(
            compiler.statement(Post._base_manager.filter(condition)).query.sql_with_params()
        )
        sizes.append(len(compiler._id_sets))
    if selected is None or bound is Bound.UPPER:
        assert queries[0] == queries[1]
    else:
        expected_schema = parse_zed(
            text.replace("permission read = " + expression, "permission read = " + selected)
        )
        compiler = Compiler(expected_schema, ACTOR, "default")
        condition = compiler.holds(ROOT, read._model_at(Post), bound)
        expected = compiler.statement(Post._base_manager.filter(condition)).query.sql_with_params()
        assert queries[1] == expected
        assert queries[0] != queries[1]
        assert sizes[1] < sizes[0]


@pytest.mark.parametrize("deadline_case", ["expired", "fenced", "unfenced"])
@pytest.mark.parametrize("tagged_part", ["arm", "union", "outer", "site"])
def test_yes_retains_source_and_enclosing_deadlines(
    settings, monkeypatch, deadline_case, tagged_part
):
    settings.REBAC_ACTOR_PROFILES = False
    text = SCHEMA.replace(
        "(viewer + admin->member) & (viewer + staff->member)",
        "(viewer + admin->member) & authenticated",
    )
    if tagged_part == "site":
        text = text.replace(
            "(viewer + admin->member) & authenticated", "(viewer + admin->member) & viewer"
        )
    local = install_schema(text)
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [grant(), RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR)]
    )
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    deadline = now + timedelta(minutes=-1 if deadline_case == "expired" else 1)
    policy = read._policy(local)
    expr = policy.schema.get_permission(*ROOT).expression
    tagged = (
        expr.left.right if tagged_part == "arm" else expr.left if tagged_part == "union" else expr
    )
    policy = replace(
        policy,
        key=(*policy.key, "source-override"),
        tagged=TaggedComposition(
            policy.schema,
            {} if tagged_part == "site" else {id(tagged): ArmTag(deadline, "temporary-role")},
            {id(tagged): ArmTag(deadline, "temporary-limit")} if tagged_part == "site" else {},
        ),
        selected_at=now,
        caveat_deadlines=(deadline,) if deadline_case == "fenced" else (),
        true_unions={},
    )
    monkeypatch.setattr(read, "_policy", lambda backend: policy)
    sql = []
    results = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            condition = local.queryset_filter(
                model=Post, subject=ACTOR, action="read", using="default"
            )
            [scope] = condition.children
            if enabled:
                assert scope.witness is None and scope.answers == {ADMIN: True}
            rows = Post._base_manager.filter(condition)
            sql.append(rows.query.sql_with_params())
            results.append(set(rows.values_list("pk", flat=True)))
    expected = (
        ({1, 2} if deadline_case == "expired" else {1})
        if tagged_part == "site"
        else ({1} if tagged_part == "arm" else set())
        if deadline_case == "expired"
        else {1, 2}
    )
    assert results == [expected, expected]
    if tagged_part == "arm" and deadline_case != "fenced":
        assert sql[0] == sql[1]  # Proposal 0026, G5: the live sibling stays.
    else:
        assert sql[0] != sql[1]
        # The emitted selected statement still carries the source/outer deadline.
        assert connection.ops.adapt_datetimefield_value(deadline) in sql[1][1]

    if deadline_case == "fenced":
        now = deadline + timedelta(seconds=1)
        assert not rows.exists()  # A previously selected arm cannot outlive the fence.


@pytest.mark.parametrize("outside", [False, True], ids=["library", "outside-library"])
@pytest.mark.parametrize("excluded", [False, True], ids=["granting", "excluded"])
def test_a_pinned_yes_rechecks_after_revocation(settings, monkeypatch, outside, excluded):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    expression = (
        "(viewer + admin->member) - (viewer - (viewer + admin->member))"
        if excluded
        else "(viewer + admin->member) & authenticated"
    )
    local = install_schema(
        SCHEMA.replace("(viewer + admin->member) & (viewer + staff->member)", expression)
    )
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [grant(), RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR)]
    )
    with evaluator_scope():
        condition = local.queryset_filter(model=Post, subject=ACTOR, action="read", using="default")
        [pinned] = condition.children
        assert pinned.witness is None and pinned.answers == {ADMIN: True}
        prepared = Post._base_manager.filter(condition)
        assert set(prepared.values_list("pk", flat=True)) == {1, 2}
        if outside:
            generation = local_module._relationship_generation
            active_relationship_model()._base_manager.filter(relation="direct").delete()
            assert local_module._relationship_generation == generation
        else:
            local.delete_relationship(grant())

        def no_probe(*args, **kwargs):
            pytest.fail("a prepared yes must stay pinned at render")

        with monkeypatch.context() as patch, CaptureQueriesContext(connection) as captured:
            patch.setattr(read, "_constant_target_statement", no_probe)
            stale = set(prepared.values_list("pk", flat=True))
        assert len(captured) == 1 and stale == set()
        assert pinned.answers == {ADMIN: True}
        settings.REBAC_CONSTANT_ARM_REACH = False
        ordinary = set(Post.objects.with_actor(ACTOR).values_list("pk", flat=True))
        assert stale < ordinary == {1}
    settings.REBAC_CONSTANT_ARM_REACH = True
    with evaluator_scope():
        assert set(Post.objects.with_actor(ACTOR).values_list("pk", flat=True)) == {1}


@pytest.mark.parametrize(
    "unconditional", ["authenticated & authenticated", "authenticated - impossible"]
)
def test_yes_keeps_shape_true_unions_and_dangling_foreign_keys(settings, unconditional):
    settings.REBAC_ACTOR_PROFILES = False
    local = install_schema(
        """
        definition auth/user {}
        definition auth/group { relation member: auth/user }
        definition scope/role { relation member: auth/user }
        definition scope/thread {
            relation admin: scope/role // rebac:const=admin
            relation direct: auth/user
            relation impossible: auth/group
            permission read = (admin->member + direct) + ("""
        + unconditional
        + """)
        }
        definition scope/message {
            relation thread: scope/thread // rebac:field=thread
            permission read = thread->read
        }
        """
    )
    local.write_relationships([policies.grant("scope/role", "admin", "member", ACTOR)])
    with transaction.atomic():
        ScopeMessage._base_manager.bulk_create([ScopeMessage(id=1, thread_id=999)])
        statements = []
        for enabled in (False, True):
            settings.REBAC_CONSTANT_ARM_REACH = enabled
            with evaluator_scope():
                rows = ScopeMessage.objects.with_actor(ACTOR).scoped().values_list("pk", flat=True)
                assert list(rows) == [1]
                statements.append(rows.query.sql_with_params())
        assert statements[0] == statements[1]
        assert '"thread_id" IS NOT NULL' in statements[1][0]
        ScopeMessage._base_manager.filter(pk=1).delete()


@pytest.mark.parametrize("kind", ["recursion", "alias-cycle", "entered-alias", "flattened"])
def test_yes_keeps_entered_target_paths_and_flattened_unions(kind):
    from rebac.schema import parse_zed

    expressions = {
        "recursion": "permission read = (viewer + self->read) & authenticated",
        "alias-cycle": "permission read = (viewer + admin->cycle) & authenticated",
        "entered-alias": "permission read = alias + viewer\npermission alias = (self->alias + viewer) & authenticated",
        "flattened": "permission read = (viewer + admin->member) + parent->read",
    }
    text = SCHEMA.replace(
        "permission read = (viewer + admin->member) & (viewer + staff->member)",
        "relation self: blog/post // rebac:const=1\nrelation parent: blog/post\n"
        + expressions[kind],
    )
    if kind == "alias-cycle":
        text = text.replace(
            "permission alias = member",
            "permission alias = cycle + direct\npermission cycle = alias",
        )
    schema = parse_zed(text)
    statements = []
    for answers in (
        {},
        {
            ADMIN: True,
            ("blog/post", "read", "1"): True,
            ("blog/post", "alias", "1"): True,
            ("org/role", "cycle", "admin"): True,
        },
    ):
        compiler = Compiler(schema, ACTOR, "default", answers=answers, depth_limit=2)
        if kind == "alias-cycle":
            # An entered pure alias component: its ordinary revisit is cut
            # even if its standalone fixed-target probe had answered yes.
            assert ("org/role", "cycle") in compiler.program.alias_cycles
            condition = compiler._expression(
                schema.get_definition(ROOT[0]),
                schema.get_permission(*ROOT).expression,
                read._model_at(Post),
                Bound.LOWER,
                {("org/role", "cycle"): 1},
                depth_possible=True,
            )
        else:
            condition = compiler.holds(ROOT, read._model_at(Post))
        statements.append(
            compiler.statement(Post._base_manager.filter(condition)).query.sql_with_params()
        )
    assert statements[0] == statements[1]


@pytest.mark.parametrize("caveated", [False, True])
def test_yes_true_proofs_share_only_a_verdict_free_policy_shape(settings, caveated):
    settings.REBAC_ACTOR_PROFILES = False
    text = SCHEMA
    if caveated:
        text = "caveat enabled(ok bool) { ok }\n" + text.replace(
            "relation direct: auth/user", "relation direct: auth/user with enabled"
        )
    local = install_schema(text)
    if caveated:
        local.write_relationships(
            [replace(grant(), caveat_name="enabled", caveat_context={"ok": True})]
        )
    op = operation(local)
    compilers = [op.compiler(op.verdicts(ROOT), answers={ADMIN: True}) for _ in range(2)]
    for compiler in compilers:
        compiler.holds(ROOT, read._model_at(Post))
        assert compiler._true_unions
    assert (compilers[0]._true_unions is compilers[1]._true_unions) is not caveated
    assert bool(next(iter(op.policy.true_unions.values()))) is not caveated


@pytest.mark.parametrize("holds", [False, True], ids=["member", "role-holder"])
def test_yes_and_no_statement_shapes_and_unchanged_counts(settings, tmp_path, holds):
    settings.REBAC_ACTOR_PROFILES = False
    # Both fixed roles are unfiltered, but neither is an own disjunct because
    # their unions sit under an intersection. A yes must shorten both unions.
    local = install_schema(
        SCHEMA.replace(
            '// rebac:const={"target_id":"staff","filters":{"title":"public"}}',
            "// rebac:const=staff",
        )
    )
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR),
            *([grant(), grant("staff")] if holds else []),
        ]
    )
    measurements = []
    statements = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            op = operation(local)
            with CaptureQueriesContext(connection) as first:
                condition = local.queryset_filter(
                    model=Post, subject=ACTOR, action="read", using="default"
                )
                [scope] = condition.children
                rows = Post._base_manager.filter(condition).values_list("pk", flat=True)
                assert set(rows) == ({1, 2} if holds else {1})
            with CaptureQueriesContext(connection) as again:
                condition = local.queryset_filter(
                    model=Post, subject=ACTOR, action="read", using="default"
                )
                assert set(Post._base_manager.filter(condition).values_list("pk", flat=True)) == (
                    {1, 2} if holds else {1}
                )
            kept = read._scope_statement(op, Post, ROOT, answers=scope.answers)
            assert isinstance(kept, read._Kept)
            sql, _ = rows.query.sql_with_params()
            statements.append(sql)
            measurements.append(
                {
                    "enabled": enabled,
                    "sql_bytes": len(sql.encode()),
                    "id_sets": len(kept.definitions),
                    "statements": [len(first), len(again)],
                }
            )
    assert measurements[0]["statements"] == [1, 1]
    assert measurements[1]["statements"] == [2, 1]  # The 0.41.1 count, yes or no.
    assert measurements[1]["sql_bytes"] < measurements[0]["sql_bytes"]
    assert measurements[1]["id_sets"] < measurements[0]["id_sets"]
    assert statements[1].count("UNION") < statements[0].count("UNION")
    # A report artifact from this verification run, not a separate benchmark.
    (tmp_path / "reach-statement-shapes.json").write_text(
        json.dumps(
            {
                "vendor": connection.vendor,
                "storage": settings.REBAC_LOCAL_BACKEND_STORAGE,
                "holds": holds,
                "measurements": measurements,
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


def test_yes_retains_a_union_when_an_inherited_choice_changes_its_target(settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = False
    local = install_schema("""
        definition auth/user {}
        definition scope/role { relation member: auth/user }
        definition scope/thread {
            relation admin: scope/role // rebac:const=admin
            relation direct: auth/user
            permission read = admin->member + direct
        }
        definition scope/message {
            relation thread: scope/thread // rebac:field=thread
            relation fixed: scope/thread // rebac:const=1
            relation direct: auth/user
            permission nested = (fixed->read + direct) & authenticated
            permission read = thread->read + nested
        }
    """)
    ScopeThread._base_manager.bulk_create([ScopeThread(id=n) for n in (1, 2)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=n, thread_id=n) for n in (1, 2)])
    role = policies.grant("scope/role", "admin", "member", ACTOR)
    local.write_relationships(
        [
            role,
            policies.grant("scope/thread", 1, "direct", ACTOR),
            policies.grant("scope/message", 2, "direct", ACTOR),
        ]
    )
    with evaluator_scope():
        # Preserve the inherited advisory yes, then revoke its constant arm.
        initial = local.queryset_filter(
            model=ScopeMessage, subject=ACTOR, action="read", using="default"
        )
        assert initial.children[0].inherited == (("scope/thread", "read"),)
        local.delete_relationship(role)
        results = []
        for enabled in (False, True):
            settings.REBAC_CONSTANT_ARM_REACH = enabled
            condition = local.queryset_filter(
                model=ScopeMessage, subject=ACTOR, action="read", using="default"
            )
            [pinned] = condition.children
            assert pinned.inherited == (("scope/thread", "read"),)
            if enabled:
                # A correct, fresh target answer holds through its direct
                # fallback, which the inherited choice's recheck omits.
                assert pinned.answers[("scope/thread", "read", "1")] is True
            results.append(
                set(ScopeMessage._base_manager.filter(condition).values_list("pk", flat=True))
            )
        assert results == [{2}, {2}]


def test_yes_does_not_open_a_recursive_alias_with_a_null_target_column(settings):
    settings.REBAC_ACTOR_PROFILES = False
    local = install_schema(
        """
        definition auth/user {}
        definition org/role {
            relation direct: auth/user
            permission member = direct
        }
        definition blog/codedfolder {
            relation parent: blog/codedfolder // rebac:field=parent
            relation admin: org/role // rebac:const=admin
            relation viewer: auth/user
            permission view = admin->member + parent->view
            permission read = (view + viewer) & authenticated
        }
        """
    )
    CodedFolder._base_manager.bulk_create(
        [
            CodedFolder(id=1, code=None),
            CodedFolder(id=2, code="a"),
            CodedFolder(id=3, code="b", parent_id="a"),
        ]
    )
    local.write_relationships([grant()])
    results = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            condition = local.queryset_filter(
                model=CodedFolder, subject=ACTOR, action="read", using="default"
            )
            [scope] = condition.children
            assert scope.witness is None
            assert scope.answers == ({ADMIN: True} if enabled else {})
            results.append(
                set(CodedFolder._base_manager.filter(condition).values_list("pk", flat=True))
            )
    # _flat_self_fk's ordinary result is incomplete for the NULL code. Pin
    # on/off equality, not that result as the policy's intended grant set.
    assert results[1] == results[0]


def test_yes_does_not_open_an_expired_source_tagged_alias(settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = False
    local = install_schema(
        SCHEMA.replace(
            "permission read = (viewer + admin->member) & (viewer + staff->member)",
            "relation y: auth/user\n"
            "permission alias = admin->member + y\npermission read = viewer + alias",
        )
    )
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [grant(), RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR)]
    )
    now = timezone.now()
    policy = read._policy(local)
    expr = policy.schema.get_permission(*ROOT).expression
    # _policy retains an expired extend override's `+ alias` reference,
    # with the deadline on that reference rather than on admin->member.
    policy = replace(
        policy,
        key=(*policy.key, "expired-alias"),
        tagged=TaggedComposition(
            policy.schema, {id(expr.right): ArmTag(now - timedelta(minutes=1), "extend:1")}, {}
        ),
        selected_at=now,
        caveat_deadlines=(),
        true_unions={},
        constant_arms={},
        inherited={},
    )
    monkeypatch.setattr(read, "_policy", lambda backend: policy)
    results = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            condition = local.queryset_filter(
                model=Post, subject=ACTOR, action="read", using="default"
            )
            [scope] = condition.children
            if enabled:
                assert scope.witness is None and scope.answers == {ADMIN: True}
            results.append(set(Post._base_manager.filter(condition).values_list("pk", flat=True)))
    assert results == [{1}, {1}]


def test_yes_keeps_an_opened_alias_in_the_target_path(settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_DEPTH_LIMIT = 1
    local = install_schema(
        """
        definition auth/user {}
        definition blog/post {
            relation viewer: auth/user
            relation parent: blog/post
            relation self: blog/post // rebac:const=1
            permission alias = self->hop + viewer
            permission hop = parent->alias
            permission read = (alias + viewer) & authenticated
        }
        """
    )
    Post._base_manager.bulk_create([Post(id=n, title=str(n)) for n in (1, 2, 3)])
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("blog/post", "1"), "parent", SubjectRef.of("blog/post", "2")
            ),
            RelationshipTuple(ObjectRef("blog/post", "2"), "viewer", ACTOR),
        ]
    )
    results = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            condition = local.queryset_filter(
                model=Post, subject=ACTOR, action="read", using="default"
            )
            [scope] = condition.children
            if enabled:
                assert scope.witness is None
                assert scope.answers == {("blog/post", "hop", "1"): True}
            results.append(set(Post._base_manager.filter(condition).values_list("pk", flat=True)))
    # Forgetting the opened alias restarts hop's depth budget. The recursive
    # alias refusal also protects this case, before the path proof is reached.
    assert results == [{2}, {2}]


def test_yes_leaves_a_union_under_intersection_in_double_subtraction_alone():
    from rebac.schema import parse_zed

    schema = parse_zed(
        SCHEMA.replace(
            "permission read = (viewer + admin->member) & (viewer + staff->member)",
            "relation x: auth/user\nrelation y: auth/user\nrelation z: auth/user\n"
            "permission read = y - (y - ((admin->member + x) & z))",
        )
    )
    queries = []
    for answers in ({}, {ADMIN: True}):
        compiler = Compiler(schema, ACTOR, "default", answers=answers)
        condition = compiler.holds(ROOT, read._model_at(Post), Bound.LOWER)
        queries.append(
            compiler.statement(Post._base_manager.filter(condition)).query.sql_with_params()
        )
    # The intersection keeps De Morgan from splitting this union before its
    # selection branch. This pins placement, not an overgrant counterexample.
    assert queries[0] == queries[1]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("(staff->member + admin->member + viewer) & authenticated", {1, 2}),
        ("(staff->member + viewer) & (admin->member + viewer)", {1}),
    ],
    ids=["same-union", "sibling-unions"],
)
def test_yes_selects_only_the_true_candidate_in_a_mixed_answer_map(settings, expression, expected):
    settings.REBAC_ACTOR_PROFILES = False
    local = install_schema(
        SCHEMA.replace('{"target_id":"staff","filters":{"title":"public"}}', "staff").replace(
            "(viewer + admin->member) & (viewer + staff->member)", expression
        )
    )
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships(
        [grant(), RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR)]
    )
    results = []
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope():
            condition = local.queryset_filter(
                model=Post, subject=ACTOR, action="read", using="default"
            )
            [scope] = condition.children
            if enabled:
                assert scope.witness is None and scope.answers == {ADMIN: True, STAFF: False}
            results.append(set(Post._base_manager.filter(condition).values_list("pk", flat=True)))
    assert results == [expected, expected]


def test_yes_does_not_select_an_arm_folded_by_an_own_negative(local):
    Post._base_manager.bulk_create([Post(id=1, title="one"), Post(id=2, title="two")])
    local.write_relationships([RelationshipTuple(ObjectRef("blog/post", "1"), "viewer", ACTOR)])
    schema = read._policy(local).schema
    queries = []
    for answers in ({}, {ADMIN: True}):
        # Force the defensive own-negative/reach-yes mismatch. Current facts
        # would answer no; selecting this folded arm would lose the viewer.
        compiler = Compiler(schema, ACTOR, "default", fold=OWN, answers=answers)
        condition = compiler.holds(OWN, read._model_at(Post), Bound.LOWER)
        rows = compiler.statement(Post._base_manager.filter(condition))
        queries.append(rows.query.sql_with_params())
        assert set(rows.values_list("pk", flat=True)) == {1}
    assert queries[0] == queries[1]
