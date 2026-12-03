"""Fixed-target preparation and guarded negative lowering; yes leaves the SQL alone."""

from __future__ import annotations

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
from tests.testapp.models import Post, ScopeMessage, ScopePart, ScopeThread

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
def test_expiration_in_the_target_keeps_answers_but_not_authority(settings, monkeypatch, excluded):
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
        # Boolean. The target's expiring exclusion can make that no stale.
        assert prepare(local) == ({ADMIN: not excluded}, [])
        with CaptureQueriesContext(connection) as captured:
            stale = set(prepared.values_list("pk", flat=True))
        assert len(captured) == 1
        assert pinned.answers == {ADMIN: not excluded}
        settings.REBAC_CONSTANT_ARM_REACH = False
        ordinary = set(Post.objects.with_actor(ACTOR).values_list("pk", flat=True))
        settings.REBAC_CONSTANT_ARM_REACH = True
        assert stale == {1} and stale <= ordinary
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
def test_the_switch_preserves_rows_and_yes_keeps_data_sql(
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
    if member or profiles:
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


@pytest.mark.parametrize("held", [False, True])
def test_own_batch_supplies_an_equivalent_reach_answer_only_when_needed(
    local, settings, monkeypatch, held
):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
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
    keyed = read._scope_statement(op, Post, OWN, witness=scope.witness, answers=scope.answers)
    ordinary = read._scope_statement(op, Post, OWN, witness=scope.witness)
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
    assert read._statements[key] is keyed


def test_the_pinned_map_keys_the_compiler_and_rendering_does_not_prepare(
    local, settings, monkeypatch
):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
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
            assert key in read._statements
        refreshed = read.scope_expression(
            backend=local, model=Post, action="read", actor=ACTOR, using="default"
        )
        assert refreshed.answers == {ADMIN: True, STAFF: False}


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


def test_unknown_answers_and_switch_off_keep_the_original_key(local, settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = False
    op = operation(local)
    ordinary = read._scope_statement(op, Post, ROOT)
    settings.REBAC_CONSTANT_ARM_REACH = True

    # Without an evaluator nothing is discovered and the map stays empty.
    def unexpected(*args, **kwargs):
        pytest.fail("reach preparation was not eligible")

    monkeypatch.setattr(read.CompileProgram, "constant_questions", unexpected)
    scope = read.scope_expression(
        backend=local, model=Post, action="read", actor=ACTOR, using="default"
    )
    assert scope.answers == {}
    assert read._scope_statement(op, Post, ROOT, answers=scope.answers) is ordinary
    key = (*op.shape, "scope", Post._meta.label_lower, ROOT, False, (), None)
    assert read._statements[key] is ordinary
    settings.REBAC_CONSTANT_ARM_REACH = False
    with evaluator_scope():
        disabled = read.scope_expression(
            backend=local, model=Post, action="read", actor=ACTOR, using="default"
        )
        assert disabled.answers == {}
        assert (
            read._scope_statement(operation(local), Post, ROOT, answers=disabled.answers)
            is ordinary
        )
    unknown = read._Scope(
        local, Post, "read", ACTOR, "default", op.policy, op.verdicts(ROOT), answers={ADMIN: None}
    )
    assert unknown.answers == {}
    assert read._scope_statement(op, Post, ROOT, answers=unknown.answers) is ordinary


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
    assert preparations[0][1] == {"fresh": False, "reach": ROOT}
    assert preparations[1][1] == {"fresh": True, "reach": ROOT}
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


def test_a_shared_probe_preserves_each_consumers_retention(local):
    evaluator = PermissionEvaluator()
    calls = []

    def decide(indices):
        calls.append(indices)
        return [True] * len(indices)

    # Equal SQL is executed once, but an unkeepable own negative must remain
    # unknown while reach gets its usable fresh Boolean.
    statements = [("same", None), ("same", None)]
    assert evaluator._constant_witness_batch(
        local, statements, lambda indices: [False] * len(indices), reach={1: ((1,), (1,))}
    ) == [None, False]
    assert evaluator._constant_witness_batch(
        local, statements, decide, reach={1: ((2,), (2,))}
    ) == [None, True]
    assert calls == [[1]]
    # The reach-only refresh did not change the retained own negative.
    assert evaluator._constant_witness_batch(
        local, statements, decide, reach={1: ((2,), (2,))}
    ) == [None, True]
    assert calls == [[1]]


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
            if False not in forced.values():
                assert rows.query.sql_with_params() == ordinary_sql, context
            if name == "true":
                assert found == expected, context
                assert selected == expected & {1, 3}, context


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
