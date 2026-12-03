"""Fixed-target preparation, pinned scope answers and keys, without lowering."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Subquery
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rebac import ObjectRef, RelationshipTuple, SubjectRef, evaluator_scope, permission_expression
from rebac.backends import local as local_module
from rebac.compile import read
from rebac.composition import ArmTag, TaggedComposition
from rebac.evaluator import PermissionEvaluator
from rebac.models import active_relationship_model
from rebac.testing import install_schema
from rebac.types import Consistency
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
def test_the_switch_preserves_data_sql_and_rows(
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
    for enabled in (False, True):
        settings.REBAC_CONSTANT_ARM_REACH = enabled
        with evaluator_scope(), CaptureQueriesContext(connection) as captured:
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
        # These are the actual executing data statements, including the
        # enumeration's named-id branches. Only preparation may differ.
        statements.append(
            [
                query["sql"]
                for query in captured.captured_queries
                if '"testapp_post"' in query["sql"]
            ]
        )
    expected = [public.pk, private.pk] if action == "own" and member else [public.pk]
    assert results == [expected, expected]
    assert statements[0]
    assert statements[0] == statements[1]
    assert prepared and all(scope.operation is None for scope in prepared)
    assert any(scope.answers for scope in prepared)


@pytest.mark.parametrize("held", [False, True])
def test_scope_batch_shares_own_and_reach_signatures(local, settings, monkeypatch, held):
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
    assert scope.answers == {ADMIN: held}
    assert len(captured) == len(probes) == 1
    op = operation(local)
    keyed = read._scope_statement(op, Post, OWN, witness=scope.witness, answers=scope.answers)
    ordinary = read._scope_statement(op, Post, OWN, witness=scope.witness)
    assert isinstance(keyed, read._Kept) and isinstance(ordinary, read._Kept)
    assert (keyed.sql, keyed.params) == (ordinary.sql, ordinary.params)
    assert keyed is not ordinary
    key = (
        *op.shape,
        "scope",
        Post._meta.label_lower,
        OWN,
        "constant" if held else True,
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
    assert statements[0].sql == statements[1].sql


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


def test_cached_own_gate_can_leave_irrelevant_reach_questions_unknown(local, settings):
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
    with evaluator_scope():
        assert read._constant_witness(operation(local), OWN) is True
        with CaptureQueriesContext(connection) as captured:
            scope = read.scope_expression(
                backend=local, model=Post, action="own", actor=ACTOR, using="default"
            )
        assert not captured
        assert scope.witness is True
        assert scope.answers == {ADMIN: True}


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
