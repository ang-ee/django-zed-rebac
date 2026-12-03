"""A single check may authorize through the existing row scope, never deny through it."""

from __future__ import annotations

import json
import random
from contextlib import nullcontext
from datetime import UTC, datetime
from uuid import UUID

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection, models, transaction
from django.db.models import Q
from django.test.utils import isolate_apps
from django.utils import timezone

from rebac import CheckItem, ObjectRef, RelationshipTuple, SubjectRef, evaluator_scope
from rebac.checks import check_setting_types
from rebac.compile import read
from rebac.conf import _DEFAULTS, app_settings
from rebac.errors import PermissionDepthExceeded
from rebac.models import active_relationship_model
from rebac.schema.ast import ConstBinding, PermArrow, PermBinOp
from rebac.testing import install_schema
from rebac.types import CheckResult, Consistency
from tests import mechanism_policies as policies
from tests.test_compile_semantics import BASE, CAVEATED
from tests.test_even_exclusion_facts import thread_fixture
from tests.testapp.models import Folder, Post, ScopeMessage, ScopePart, ScopeThread

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.pg_delta]
MEMBER, ADMIN = policies.MEMBER, policies.ADMIN
ROLE = ("org/role", "member", "admin")
SCHEMA = """
definition auth/user {}
definition org/role { relation direct: auth/user permission member = direct }
definition blog/folder {
    relation admin: org/role // rebac:const=admin
    relation viewer: auth/user
    relation editor: auth/user
    relation owner: auth/user
    permission read = (admin->member + viewer) + (editor + owner)
}
definition blog/post {
    relation admin: org/role // rebac:const=admin
    relation own: auth/user
    relation a: blog/folder // rebac:field=folder
    relation b: blog/folder // rebac:field=folder
    permission read = (own + admin->member) & (a->read + b->read)
    permission union = (a->read + b->read) + own
    permission own_first = own + admin->member
}
"""


@pytest.fixture(params=["denormalized", "registry"], autouse=True)
def storage(request, settings, monkeypatch):
    settings.REBAC_LOCAL_BACKEND_STORAGE = request.param
    settings.REBAC_CHECK_ROW_SCOPE = True
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = False
    settings.REBAC_ACTOR_PROFILES = False
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)


@pytest.fixture
def local():
    backend = install_schema(SCHEMA)
    Folder._base_manager.bulk_create([Folder(id=n, name=str(n)) for n in (1, 2)])
    Post._base_manager.bulk_create(
        [Post(id=n, title=str(n), folder_id=n if n < 3 else None) for n in (1, 2, 3)]
    )
    backend.write_relationships(
        [
            policies.grant("org/role", "admin", "direct", ADMIN),
            policies.grant("org/role", "other", "direct", MEMBER),
            policies.grant("blog/folder", 1, "viewer"),
            policies.grant("blog/post", 1, "own"),
        ]
    )
    return backend


def ask(local, id_="1", *, actor=MEMBER, action="read", type_="blog/post", **kwargs):
    return local.check_access(
        subject=actor, action=action, resource=ObjectRef(type_, id_), **kwargs
    )


def capture(call):
    executed = []

    def record(execute, sql, params, many, context):
        # Django's statement, before psycopg wraps an iterator in a DECLARE whose cursor
        # name carries a running counter under client-side binding.
        executed.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        result = call()
    return result, executed


def outcome(call):
    try:
        return call()
    except PermissionDepthExceeded as error:
        return type(error), str(error)


@pytest.fixture
def attempts(monkeypatch):
    original = read._row_verdicts
    calls = []

    def traced(*args, **kwargs):
        rows, sql = capture(lambda: list(original(*args, **kwargs)))
        calls.append((rows, sql))
        return iter(rows)

    monkeypatch.setattr(read, "_row_verdicts", traced)
    return calls


def force_choices(monkeypatch, *, answers=None, inherited=False):
    """Replace remembered choices, not the readers used by ordinary recovery."""
    original = read._constant_witnesses

    def prepared(operation, keys, **kwargs):
        witnesses, reached = original(operation, keys, **kwargs)
        if kwargs.get("inherited"):
            if inherited:
                witnesses = (witnesses[0], *(True for _ in keys[1:]))
            if answers is not None:
                reached = answers
        return witnesses, reached

    monkeypatch.setattr(read, "_constant_witnesses", prepared)


@pytest.mark.parametrize("value", [False, True, "True", "False", 0, 1, None])
def test_setting_is_typed_and_default_off(settings, value):
    assert _DEFAULTS["REBAC_CHECK_ROW_SCOPE"] is False
    settings.REBAC_CHECK_ROW_SCOPE = value
    assert app_settings.REBAC_CHECK_ROW_SCOPE is (value is True)
    issues = [issue for issue in check_setting_types() if "REBAC_CHECK_ROW_SCOPE" in issue.msg]
    assert [issue.id for issue in issues] == ([] if type(value) is bool else ["rebac.E028"])


GENERATORS = [
    policies.application_shaped,
    policies.subtracting_constants,
    policies.nested_exclusions,
]
# The default suite keeps the configuration deployments run (even-exclusion facts and profiles on)
# with reach both ways, three actor shapes and two models, in both storage layouts; the slow tier,
# nightly on SQLite and PostgreSQL, adds the anonymous actor, the settings off and the third model.
# Each cell is its own database setup, which on PostgreSQL is what a cell costs.
SLOW = pytest.mark.slow
ACTORS = [
    MEMBER,
    ADMIN,
    policies.group("g1"),
    pytest.param(SubjectRef.of("auth/anonymous", "*"), marks=SLOW),
]
MODELS = [ScopeThread, ScopeMessage, pytest.param(ScopePart, marks=SLOW)]
DEPLOYED = [pytest.param(False, marks=SLOW), True]


@pytest.mark.parametrize("generate", GENERATORS)
@pytest.mark.parametrize("seed", policies.seeds(4, fast=1))
@pytest.mark.parametrize("actor", ACTORS)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("reach", [False, True])
@pytest.mark.parametrize("even", DEPLOYED)
@pytest.mark.parametrize("profiles", DEPLOYED)
def test_generated_complete_results_equal(
    generate, seed, actor, model, reach, even, profiles, settings
):
    local = thread_fixture(generate, seed)
    settings.REBAC_CONSTANT_ARM_REACH = reach
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    settings.REBAC_ACTOR_PROFILES = profiles
    ids = list(model._base_manager.order_by("pk").values_list("pk", flat=True))
    results = []
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        with evaluator_scope():
            results.append(
                [
                    outcome(
                        lambda id_=id_: ask(
                            local, str(id_), actor=actor, type_=model._meta.rebac_resource_type
                        )
                    )
                    for id_ in ids
                ]
            )
    assert results[0] == results[1]


def all_questions(schema):
    pending = [
        (definition, p.expression)
        for definition in schema.definitions
        for p in definition.permissions
    ]
    questions = set()
    while pending:
        definition, expr = pending.pop()
        if isinstance(expr, PermBinOp):
            pending.extend(((definition, expr.left), (definition, expr.right)))
        elif isinstance(expr, PermArrow):
            relation = next(r for r in definition.relations if r.name == expr.via)
            if isinstance(relation.backing, ConstBinding):
                questions.add(
                    (relation.allowed_subjects[0].type, expr.target, relation.backing.target_id)
                )
    return sorted(questions)


@pytest.mark.parametrize("generate", GENERATORS)
@pytest.mark.parametrize("seed", policies.seeds(4, fast=1))
@pytest.mark.parametrize("actor", ACTORS)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("even", DEPLOYED)
@pytest.mark.parametrize("profiles", DEPLOYED)
@pytest.mark.parametrize("witness", [None, False])
def test_forced_scope_true_implies_ordinary_point(
    generate, seed, actor, model, even, profiles, witness, settings
):
    local = thread_fixture(generate, seed)
    settings.REBAC_ACTOR_PROFILES = profiles
    key = model._meta.rebac_resource_type, "read"
    native = {pk: str(pk) for pk in model._base_manager.values_list("pk", flat=True)}
    with evaluator_scope():
        op = read._Operation.begin(local, actor, "default")
        compiler = op.compiler(op.verdicts(key))
        targets = tuple(
            target
            for target in op.policy.program.inherited_targets(key)
            if compiler.constant_arms(target)
        )
        ordinary = {wire for wire in native.values() if read._point(op, key, wire, "lower")}
        questions = all_questions(op.policy.schema)  # Includes odd-only occurrences.
        rng = random.Random(seed)
        for fact in (False, True, "random"):
            answers = {
                q: rng.choice([False, True]) if fact == "random" else fact for q in questions
            }
            for inherited in ((), targets):
                scope = read._Scope(
                    local,
                    model,
                    "read",
                    actor,
                    "default",
                    op.policy,
                    op.verdicts(key),
                    witness=witness,
                    inherited=inherited,
                    answers=answers,
                    even_exclusion_facts=even,
                )
                admitted = {
                    native[value]
                    for value, held in read._row_verdicts(model, "id", native, Q(scope), "default")
                    if held
                }
                assert admitted <= ordinary, (generate.__name__, seed, actor, key, fact, inherited)


@pytest.mark.parametrize("actor,action", [(ADMIN, "read"), (MEMBER, "union")])
def test_actual_attempt_is_smaller_than_point(local, settings, attempts, actor, action, tmp_path):
    if actor == MEMBER:
        # A member's role can include other roles, as in the composed policy.
        # The small direct-role fixture alone need not repay the row wrapper.
        local = install_schema(
            SCHEMA.replace(
                "relation direct: auth/user permission member = direct",
                "relation direct: auth/user relation includes: org/role permission member = direct + includes->member",
            )
        )
    statements = []

    def executed(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    with evaluator_scope(), connection.execute_wrapper(executed):
        op = read._Operation.begin(local, actor, "default")
        assert read._point(op, ("blog/post", action), "1", "lower")
        ordinary = statements[-1]
        statements.clear()
        result = ask(local, actor=actor, action=action)
    assert result == CheckResult.has()
    assert len(attempts) == 1 and attempts[0][0] == [(1, True)]
    [sql] = [sql for sql in statements if 'AS "case1"' in sql]
    # Compare both executing statements before driver interpolation, including
    # their outer wrappers; never compare an expanded query to a template.
    assert len(sql.encode()) < len(ordinary.encode())
    (tmp_path / "scope-size.json").write_text(
        json.dumps(
            {
                "storage": app_settings.REBAC_LOCAL_BACKEND_STORAGE,
                "actor": actor.subject_id,
                "action": action,
                "scope_bytes": len(sql.encode()),
                "point_bytes": len(ordinary.encode()),
            },
            sort_keys=True,
        )
        + "\n"
    )


@pytest.mark.parametrize("stale", ["no", "yes", "inherited"])
def test_stale_choices_recover_grants_and_recheck_denials(
    local, settings, monkeypatch, attempts, stale
):
    if stale == "no":
        local.delete_relationship(policies.grant("blog/folder", 1, "viewer"))
        local.delete_relationship(policies.grant("blog/post", 1, "own"))
        local.write_relationships([policies.grant("org/role", "admin", "direct", MEMBER)])
        force_choices(monkeypatch, answers={ROLE: False})
        action, denied = "read", "3"
    else:
        local.delete_relationship(policies.grant("blog/post", 1, "own"))
        local.write_relationships([policies.grant("org/role", "admin", "direct", MEMBER)])
        with evaluator_scope():
            assert ask(local, action="union").allowed
        attempts.clear()
        local.delete_relationship(policies.grant("org/role", "admin", "direct", MEMBER))
        force_choices(
            monkeypatch,
            answers={ROLE: True} if stale == "yes" else {},
            inherited=stale == "inherited",
        )
        action, denied = "union", "2"
    for wire, expected in (("1", CheckResult.has()), (denied, CheckResult.no())):
        with evaluator_scope():
            result = ask(local, wire, action=action)
        settings.REBAC_CHECK_ROW_SCOPE = False
        with evaluator_scope():
            ordinary = ask(local, wire, action=action)
        settings.REBAC_CHECK_ROW_SCOPE = True
        assert result == ordinary == expected
    assert attempts and not any(held for rows, _ in attempts for _, held in rows)


def test_explicit_consistency_keeps_ordinary_statements_after_grant(
    local, settings, monkeypatch, attempts
):
    local.delete_relationship(policies.grant("blog/folder", 1, "viewer"))
    local.delete_relationship(policies.grant("blog/post", 1, "own"))
    found = []
    with evaluator_scope():
        expression = read.scope_expression(
            backend=local, model=Post, action="read", actor=MEMBER, using="default"
        )
        assert expression.answers[ROLE] is False
        local.write_relationships([policies.grant("org/role", "admin", "direct", MEMBER)])

        def unexpected(**kwargs):
            pytest.fail("explicit consistency must not prepare a scope")

        monkeypatch.setattr(read, "scope_expression", unexpected)
        for enabled in (False, True):
            settings.REBAC_CHECK_ROW_SCOPE = enabled
            found.append(capture(lambda: ask(local, consistency=Consistency.FULLY_CONSISTENT)))
    assert found[0] == found[1] and found[0][0] == CheckResult.has()
    assert not attempts


@pytest.mark.parametrize(
    "condition",
    [
        "setting",
        "evaluator",
        "context",
        "empty-context",
        "canonical",
        "stored-model",
        "unmodeled",
        "explicit-consistency",
        "uncommitted",
    ],
)
def test_eligibility_prevents_preparation(local, settings, monkeypatch, condition):
    kwargs = {}
    bracket = evaluator_scope
    if condition == "setting":
        settings.REBAC_CHECK_ROW_SCOPE = False
    elif condition == "evaluator":
        bracket = nullcontext
    elif condition in ("context", "empty-context"):
        kwargs["context"] = {"unused": True} if condition == "context" else {}
    elif condition == "canonical":
        kwargs["id_"] = "01"
    elif condition == "explicit-consistency":
        kwargs["consistency"] = Consistency.FULLY_CONSISTENT
    elif condition in ("stored-model", "unmodeled"):
        type_ = "test/roleanchor" if condition == "stored-model" else "test/no_model"
        local = install_schema(
            "definition auth/user {}\ndefinition "
            + type_
            + " { relation viewer: auth/user permission read = viewer }"
        )
        kwargs["type_"] = type_

    def unexpected(**kwargs):
        pytest.fail(f"{condition}: row-scope preparation must not run")

    monkeypatch.setattr(read, "scope_expression", unexpected)
    with transaction.atomic() if condition == "uncommitted" else nullcontext():
        if condition == "uncommitted":
            local.write_relationships([policies.grant("org/role", "other", "direct", ADMIN)])
        with bracket():
            on, sql = capture(lambda: ask(local, **kwargs))
        settings.REBAC_CHECK_ROW_SCOPE = False
        with bracket():
            off, ordinary = capture(lambda: ask(local, **kwargs))
    assert on == off and sql == ordinary


def test_own_positive_rechecks_before_scope_preparation(local, settings, monkeypatch):
    original = read.scope_expression
    prepared = []

    def traced(**kwargs):
        prepared.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(read, "scope_expression", traced)
    found = []
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        local.write_relationships([policies.grant("org/role", "admin", "direct", ADMIN)])
        prepared.clear()
        with evaluator_scope():
            calls = [capture(lambda: ask(local, actor=ADMIN, action="own_first")) for _ in range(2)]
            assert [result for result, _ in calls] == [CheckResult.has()] * 2
            assert not prepared
            # Bypass the library's generation invalidation while the positive is remembered.
            active_relationship_model()._base_manager.filter(relation="direct").delete()
            assert ask(local, actor=ADMIN, action="own_first") == CheckResult.no()
            found.append(calls)
    assert found[0] == found[1]


@pytest.mark.parametrize("kind", ["reach-off", "no-fixed-arm", "own-negative", "own-only-reach"])
def test_no_advice_has_no_attempt(local, settings, attempts, kind):
    settings.REBAC_ACTOR_PROFILES = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = True
    action, id_ = "read", "1"
    if kind in ("own-negative", "own-only-reach"):
        action, id_ = "own_first", "2"
        settings.REBAC_CONSTANT_ARM_REACH = kind == "own-only-reach"
    elif kind == "reach-off":
        settings.REBAC_CONSTANT_ARM_REACH = False  # The intersection has no inherited targets.
    else:
        local = install_schema(
            SCHEMA.replace(
                "permission read = (own + admin->member) & (a->read + b->read)",
                "permission read = own",
            )
        )
    found = []
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        with evaluator_scope():
            found.append(capture(lambda: ask(local, id_, action=action)))
    assert found[0] == found[1]
    if kind in ("own-negative", "own-only-reach"):
        assert found[0][0] == CheckResult.no()
    assert not attempts


def test_inherited_advice_works_without_reach(local, settings, attempts):
    settings.REBAC_CONSTANT_ARM_REACH = False
    with evaluator_scope():
        assert ask(local, actor=ADMIN, action="union") == CheckResult.has()
    assert attempts[0][0] == [(1, True)]


def test_missing_row_misses_scope_and_keeps_tuple_point(local, attempts):
    local.write_relationships([policies.grant("blog/post", 99, "own")])
    with evaluator_scope():
        assert ask(local, "99", action="union") == CheckResult.has()
    assert attempts and attempts[0][0] == []


def test_missing_ungranted_row_with_advice_denies(local, settings, attempts):
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        with evaluator_scope():
            assert ask(local, "99") == CheckResult.no()
    assert len(attempts) == 1 and attempts[0][0] == []


@pytest.mark.parametrize(
    "surface", ["empty", "many", "bulk", "held-fallback", "grants-all", "subjects"]
)
def test_other_surfaces_keep_identical_statements(local, settings, surface):
    items = [CheckItem(MEMBER, "read", ObjectRef("blog/post", str(n))) for n in (1, 2)]
    calls = {
        "empty": lambda: ask(local, ""),
        "many": lambda: read.check_many(backend=local, items=items, using="default"),
        "bulk": lambda: local.check_bulk_permissions(items),
        "held-fallback": lambda: local.held(
            subject=MEMBER, action="union", resource_type="blog/post", ids=["99"], context={}
        ),
        "grants-all": lambda: local.grants_all(
            subject=MEMBER, action="read", resource_type="blog/post"
        ),
        "subjects": lambda: local.lookup_subjects(
            resource=ObjectRef("blog/post", "1"), action="read", subject_type="auth/user"
        ),
    }
    found = []
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        with evaluator_scope():
            found.append(capture(calls[surface]))
    assert found[0] == found[1]


def test_shared_row_statement_preserves_held(local):
    native = {1: "1", 2: "2", 3: "3"}
    with evaluator_scope():
        scope = read.scope_q(
            backend=local, model=Post, action="read", actor=MEMBER, using="default"
        )
        original = (
            Post._base_manager.order_by()
            .filter(id__in=list(native))
            .values_list(
                "id",
                models.Case(
                    models.When(scope, then=models.Value(True)),
                    default=models.Value(False),
                    output_field=models.BooleanField(),
                ),
            )
        )
        expected, sql = capture(lambda: list(original))
        actual, shared = capture(
            lambda: list(read._row_verdicts(Post, "id", native, scope, "default"))
        )
    assert actual == expected and shared == sql


@pytest.mark.parametrize("mode", ["ordinary", "atomic", "explicit-consistency", "uncommitted"])
@pytest.mark.parametrize("held", [False, True])
def test_first_and_repeated_counts(local, settings, mode, held, tmp_path):
    settings.REBAC_ACTOR_PROFILES = True
    kwargs = {"consistency": Consistency.FULLY_CONSISTENT} if mode == "explicit-consistency" else {}
    found = []
    with transaction.atomic() if mode in ("atomic", "uncommitted") else nullcontext():
        if mode == "uncommitted":
            local.write_relationships([policies.grant("org/role", "another", "direct", MEMBER)])
        for enabled in (False, True):
            settings.REBAC_CHECK_ROW_SCOPE = enabled
            with evaluator_scope():
                first, sql = capture(lambda: ask(local, "1" if held else "2", **kwargs))
                second, again = capture(lambda: ask(local, "1" if held else "2", **kwargs))
            assert first == second == (CheckResult.has() if held else CheckResult.no())
            expected = ((3, 1) if held else (5, 3)) if enabled else ((2, 1) if held else (3, 2))
            if mode == "explicit-consistency":
                expected = (2, 2)
            elif mode == "uncommitted":
                expected = (2, 2) if held else (3, 3)
            assert (len(sql), len(again)) == expected
            found.append((sql, again))
    if mode in ("explicit-consistency", "uncommitted"):
        assert found[0] == found[1]
    (tmp_path / "scope-counts.json").write_text(
        json.dumps(
            {
                "storage": app_settings.REBAC_LOCAL_BACKEND_STORAGE,
                "mode": mode,
                "held": held,
                "off": [len(sql) for sql in found[0]],
                "on": [len(sql) for sql in found[1]],
            },
            sort_keys=True,
        )
        + "\n"
    )


def test_final_decision_cache_keeps_its_existing_contract(local, attempts):
    with evaluator_scope() as evaluator:
        first, _ = capture(
            lambda: evaluator.check(
                backend=local, subject=MEMBER, action="read", resource=ObjectRef("blog/post", "1")
            )
        )
        second, repeated = capture(
            lambda: evaluator.check(
                backend=local, subject=MEMBER, action="read", resource=ObjectRef("blog/post", "1")
            )
        )
    # This permission reads live FKs, so its final decision is deliberately unkeepable.
    assert first == second == CheckResult.has() and repeated
    assert len(attempts) == 2


def test_cacheable_decision_skips_attempt_until_library_write(local, attempts):
    local = install_schema("""
definition auth/user {}
definition org/role { relation member: auth/user }
definition blog/post {
    relation admin: org/role // rebac:const=admin
    relation viewer: auth/user
    permission read = (viewer + admin->member) & authenticated
}
""")
    grant = policies.grant("blog/post", 1, "viewer")
    local.write_relationships([grant])
    with evaluator_scope() as evaluator:

        def call():
            return evaluator.check(
                local, subject=MEMBER, action="read", resource=ObjectRef("blog/post", "1")
            )

        assert call() == CheckResult.has()
        again, sql = capture(call)
        assert again == CheckResult.has() and sql == []
        assert len(attempts) == 1
        local.delete_relationship(grant)
        assert call() == CheckResult.no()
        assert len(attempts) == 2


def test_live_target_reprobes_before_each_attempt(local, attempts):
    user = get_user_model().objects.create(username="point-live", is_active=True)
    local = install_schema(
        """
definition auth/user {
    relation active: auth/user // rebac:attribute={"field":"id","filters":{"is_active":true}}
}
definition blog/post {
    relation viewer: auth/user
    relation person: auth/user // rebac:const="""
        + str(user.pk)
        + """
    permission read = (viewer + person->active) & authenticated
}
"""
    )
    actor = SubjectRef.of("auth/user", str(user.pk))
    with evaluator_scope():
        first, sql = capture(lambda: ask(local, actor=actor))
        again, repeated = capture(lambda: ask(local, actor=actor))
        get_user_model()._base_manager.filter(pk=user.pk).update(is_active=False)
        revoked, denied = capture(lambda: ask(local, actor=actor))
    assert first == again == CheckResult.has() and revoked == CheckResult.no()
    assert (len(sql), len(repeated), len(denied)) == (2, 2, 3)
    assert len(attempts) == 3


@pytest.mark.parametrize("pinned", [None, False, True])
def test_caveat_uncertainty_is_decided_by_ordinary_path(local, settings, attempts, pinned):
    local = install_schema(
        "caveat allowed(ok bool) { ok }\n"
        + SCHEMA.replace("relation own: auth/user", "relation own: auth/user with allowed")
    )
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("blog/post", "1"),
                "own",
                MEMBER,
                "allowed",
                {} if pinned is None else {"ok": pinned},
            ),
            policies.grant("blog/folder", 1, "viewer"),
        ]
    )
    found = []
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        with evaluator_scope():
            found.append(ask(local))
    expected = (
        CheckResult.conditional(("ok",))
        if pinned is None
        else CheckResult.has()
        if pinned
        else CheckResult.no()
    )
    assert found == [expected, expected]
    assert attempts


@pytest.mark.parametrize("schema", [BASE, CAVEATED])
@pytest.mark.parametrize("reach", [False, True])
@pytest.mark.parametrize("even", [False, True])
@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize("extent", ["fast", pytest.param("full", marks=pytest.mark.slow)])
def test_semantics_policies_at_model_rows(schema, reach, even, profiles, extent, settings):
    settings.REBAC_CONSTANT_ARM_REACH = reach
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    settings.REBAC_ACTOR_PROFILES = profiles
    caveated = schema == CAVEATED
    target = "difference" if caveated else "read"
    schema = schema.replace("test/doc", "blog/post")
    # An additional fixed arm beneath an intersection ensures advice is prepared.
    schema = schema.replace(
        "definition blog/post {",
        "definition org/role { relation member: auth/user }\ndefinition blog/post {\n"
        " relation role: org/role // rebac:const=admin\n"
        f" permission scoped = (role->member + {target}) & authenticated\n",
    )
    local = install_schema(schema)
    Post._base_manager.bulk_create([Post(id=n, title=str(n)) for n in (1, 2, 3)])
    if caveated:
        local.write_relationships(
            [RelationshipTuple(ObjectRef("blog/post", "1"), "a", MEMBER, "ca")]
        )
    else:
        settings.REBAC_DEPTH_LIMIT = 1
        local.write_relationships(
            [
                policies.grant("blog/post", 3, "a"),
                policies.grant("blog/post", 1, "parent", SubjectRef.of("blog/post", "2")),
                policies.grant("blog/post", 2, "parent", SubjectRef.of("blog/post", "3")),
            ]
        )
    actions = (
        [p.name for p in local.schema().get_definition("blog/post").permissions]
        if extent == "full"
        else ["scoped", target]
    )
    for actor in (MEMBER, ADMIN) if extent == "full" else (MEMBER,):
        results = []
        for enabled in (False, True):
            settings.REBAC_CHECK_ROW_SCOPE = enabled
            with evaluator_scope():
                results.append(
                    [
                        outcome(
                            lambda n=n, action=action, actor=actor: ask(
                                local, str(n), actor=actor, action=action
                            )
                        )
                        for n in (1, 2, 3)
                        for action in actions
                    ]
                )
        assert results[0] == results[1]

    # Arbitrary choices may only narrow LOWER, including an own-negative fold.
    # Keep the compiler's ordinary point decision as the authority, not check's recovery.
    with evaluator_scope():
        op = read._Operation.begin(local, MEMBER, "default")
        key = "blog/post", "scoped"
        compiler = op.compiler(op.verdicts(key))
        targets = tuple(
            target
            for target in op.policy.program.inherited_targets(key)
            if compiler.constant_arms(target)
        )
        native = {n: str(n) for n in (1, 2, 3)}
        ordinary = {wire for wire in native.values() if read._point(op, key, wire, "lower")}
        questions = all_questions(op.policy.schema)
        for fact in (False, True):
            for witness in (None, False):
                for inherited in ((), targets):
                    scope = read._Scope(
                        local,
                        Post,
                        "scoped",
                        MEMBER,
                        "default",
                        op.policy,
                        op.verdicts(key),
                        witness=witness,
                        inherited=inherited,
                        answers=dict.fromkeys(questions, fact),
                        even_exclusion_facts=even,
                    )
                    admitted = {
                        native[value]
                        for value, held in read._row_verdicts(
                            Post, "id", native, Q(scope), "default"
                        )
                        if held
                    }
                    assert admitted <= ordinary, (caveated, fact, witness, inherited)


def test_depth_error_survives_a_scope_miss(settings, attempts):
    settings.REBAC_DEPTH_LIMIT = 1
    schema = BASE.replace("test/doc", "blog/post").replace(
        "definition blog/post {",
        "definition org/role { relation member: auth/user }\ndefinition blog/post {\nrelation role: org/role // rebac:const=admin\npermission scoped = (role->member + read) & authenticated\n",
    )
    local = install_schema(schema)
    Post._base_manager.bulk_create([Post(id=n, title=str(n)) for n in (1, 2, 3)])
    local.write_relationships(
        [
            policies.grant("blog/post", 3, "a"),
            policies.grant("blog/post", 1, "parent", SubjectRef.of("blog/post", "2")),
            policies.grant("blog/post", 2, "parent", SubjectRef.of("blog/post", "3")),
        ]
    )
    for enabled in (False, True):
        settings.REBAC_CHECK_ROW_SCOPE = enabled
        with evaluator_scope(), pytest.raises(PermissionDepthExceeded):
            ask(local, action="scoped")
    assert attempts and attempts[0][0] == [(1, False)]


@isolate_apps("tests.testapp")
@pytest.mark.parametrize("kind", ["integer", "text", "uuid", "alternate", "case-insensitive"])
def test_candidate_identity_kinds(kind, settings, monkeypatch, attempts):
    if kind == "case-insensitive" and connection.vendor != "sqlite":
        pytest.skip("SQLite's built-in nocase collation needs no test infrastructure")
    field = (
        models.UUIDField(primary_key=True)
        if kind == "uuid"
        else models.CharField(
            max_length=40,
            primary_key=True,
            db_collation="nocase" if kind == "case-insensitive" else None,
        )
        if kind in ("text", "case-insensitive")
        else models.BigIntegerField(primary_key=True)
    )

    class Candidate(models.Model):
        id = field
        code = models.CharField(max_length=40, unique=True)

        class Meta:
            app_label = "testapp"

    Candidate._meta.rebac_resource_type = "test/candidate"
    Candidate._meta.rebac_id_attr = "code" if kind == "alternate" else "pk"
    get_models = apps.get_models
    monkeypatch.setattr(apps, "get_models", lambda **kwargs: [*get_models(**kwargs), Candidate])
    local = install_schema("""
definition auth/user {}
definition org/role { relation member: auth/user }
definition test/candidate {
    relation admin: org/role // rebac:const=admin
    relation viewer: auth/user
    permission read = (viewer + admin->member) & authenticated
}
""")
    with connection.schema_editor() as editor:
        editor.create_model(Candidate)
    try:
        ids = [UUID(int=n) if kind == "uuid" else str(n) if kind == "text" else n for n in (1, 2)]
        if kind == "case-insensitive":
            ids = ["X", "Y"]
        Candidate._base_manager.bulk_create(
            [Candidate(id=pk, code=f"public-{n}") for n, pk in enumerate(ids, 1)]
        )
        wires = [f"public-{n}" if kind == "alternate" else str(pk) for n, pk in enumerate(ids, 1)]
        local.write_relationships([policies.grant("test/candidate", wires[0], "viewer")])
        if kind == "case-insensitive":
            # The row statement matches X for candidate x and proves X's grant.
            # The point at x has no grant: a different returned identity is a miss.
            for enabled in (False, True):
                settings.REBAC_CHECK_ROW_SCOPE = enabled
                with evaluator_scope():
                    assert ask(local, "x", type_="test/candidate") == CheckResult.no()
                    assert ask(local, "y", type_="test/candidate") == CheckResult.no()
            assert attempts[0][0] == [("X", True)]
        else:
            with evaluator_scope():
                assert ask(local, wires[0], type_="test/candidate") == CheckResult.has()
                assert ask(local, wires[1], type_="test/candidate") == CheckResult.no()
        assert len(attempts) == 2
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(Candidate)
