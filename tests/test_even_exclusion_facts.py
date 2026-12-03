"""Polarity, convergence and live rechecks for advisory facts (proposal 0027)."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from django.db import connection
from django.db.models import Exists, OuterRef, Subquery, Value
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rebac import ObjectRef, SubjectRef, evaluator_scope, permission_expression
from rebac.checks import check_setting_types
from rebac.compile import At, Bound, Compiler, predicate, read
from rebac.compile.predicate import _BOUND, _TRUE
from rebac.conf import _DEFAULTS, app_settings
from rebac.schema import parse_zed
from rebac.schema.ast import ConstBinding, PermArrow, PermBinOp
from rebac.testing import install_schema
from tests import mechanism_policies as policies
from tests.testapp.models import Folder, Post, ScopeMessage, ScopePart, ScopeThread

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.pg_delta]
MEMBER = policies.MEMBER
ADMIN = ("org/role", "member", "admin")
STAFF = ("org/role", "member", "staff")


@pytest.fixture(params=["denormalized", "registry"], autouse=True)
def storage(request, settings):
    settings.REBAC_LOCAL_BACKEND_STORAGE = request.param
    settings.REBAC_CONSTANT_ARM_REACH = True


def thread_fixture(generate, seed):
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
    return local


def compiled_rows(
    op, model, *, even, action="read", answers=None, witnessed=frozenset(), fold=None
):
    key = (model._meta.rebac_resource_type, action)
    compiler = op.compiler(
        op.verdicts(key),
        parametric=False,
        answers=answers,
        witnessed=witnessed,
        fold=fold,
        even_exclusion_facts=even,
    )
    predicate = compiler.holds(key, read._model_at(model), Bound.LOWER)
    query = compiler.statement(model._base_manager.filter(predicate))
    return set(query.values_list("pk", flat=True)), compiler


@pytest.mark.parametrize("value", [False, True, "True", "False", 0, 1, None])
def test_setting_is_typed_and_default_off(settings, value):
    assert _DEFAULTS["REBAC_EVEN_EXCLUSION_FACTS"] is False
    settings.REBAC_EVEN_EXCLUSION_FACTS = value
    assert app_settings.REBAC_EVEN_EXCLUSION_FACTS is (value is True)
    issues = [issue for issue in check_setting_types() if "REBAC_EVEN_EXCLUSION_FACTS" in issue.msg]
    assert [issue.id for issue in issues] == ([] if type(value) is bool else ["rebac.E028"])


@pytest.mark.parametrize(
    "generate",
    [policies.application_shaped, policies.subtracting_constants, policies.nested_exclusions],
)
@pytest.mark.parametrize("seed", policies.seeds(12, fast=4))
@pytest.mark.parametrize("actor", [MEMBER, policies.ADMIN])
@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize(
    "model", [ScopeThread, ScopeMessage, pytest.param(ScopePart, marks=pytest.mark.slow)]
)
def test_correct_facts_keep_equal_rows(generate, seed, actor, profiles, model, settings):
    settings.REBAC_ACTOR_PROFILES = profiles
    thread_fixture(generate, seed)
    found = []
    for even in (False, True):
        settings.REBAC_EVEN_EXCLUSION_FACTS = even
        with evaluator_scope():
            found.append(set(model.objects.with_actor(actor).values_list("pk", flat=True)))
    assert found[0] == found[1]


@pytest.mark.parametrize(
    "generate",
    [policies.application_shaped, policies.subtracting_constants, policies.nested_exclusions],
)
@pytest.mark.parametrize("seed", policies.seeds(12, fast=4))
@pytest.mark.parametrize(
    "fact", ["all-no", "all-yes", "random", "empty", "half", "extra", "witness-yes", "witness-no"]
)
def test_arbitrary_facts_only_narrow(generate, seed, fact):
    local = thread_fixture(generate, seed)
    with evaluator_scope():
        op = read._Operation.begin(local, MEMBER, "default")
    root = ("scope/thread", "read")
    # Advisory maps can outlive the occurrence that asked a question. Walk
    # all declared arrows, including odd-only questions discovery omits.
    questions = set()
    pending = [
        (definition, permission.expression)
        for definition in op.policy.schema.definitions
        for permission in definition.permissions
    ]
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
    rng = random.Random(seed)
    answers = (
        {
            question: (
                False
                if fact == "all-no"
                else True
                if fact == "all-yes"
                else rng.choice([False, True])
            )
            for question in sorted(questions)
        }
        if fact in ("all-no", "all-yes", "random")
        else {}
    )
    profile = op.profile
    assert profile is not None
    if fact == "empty":
        profile = frozenset()
    elif fact == "half":
        profile = frozenset(sorted(profile)[::2])
    elif fact == "extra":
        profile |= {("scope/thread", "blocked"), ("scope/role", "member"), ("other/type", "extra")}
    op = replace(op, profile=profile)
    probe = op.compiler(op.verdicts(root), parametric=False)
    witnessed = (
        frozenset(key for key in op.policy.program.dependencies if probe.constant_arms(key))
        if fact == "witness-yes"
        else frozenset()
    )
    fold = root if fact == "witness-no" else None
    off, _ = compiled_rows(
        op, ScopeThread, even=False, answers=answers, witnessed=witnessed, fold=fold
    )
    on, _ = compiled_rows(
        op, ScopeThread, even=True, answers=answers, witnessed=witnessed, fold=fold
    )
    assert on <= off, (generate.__name__, seed, fact, sorted(off), sorted(on))


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("kind", ["profile", "no", "filtered-no", "yes"])
@pytest.mark.parametrize("path", [False, True], ids=["tuple", "two-hop-field"])
def test_convergence_ignores_each_stale_fact(depth, kind, path, settings):
    settings.REBAC_DEPTH_LIMIT = depth
    schema, tuples = policies.converging_exclusion(kind, depth)
    if path:
        schema = schema.replace(
            "relation sparent: blog/folder",
            "relation sparent: blog/folder // rebac:field=parent__parent",
        )
    local = install_schema(schema)
    Folder._base_manager.bulk_create(
        [
            Folder(id=n, name=str(n), kind="near" if n <= depth + 1 else "far")
            for n in range(1, depth + 4)
        ]
    )
    if path:
        Folder._base_manager.bulk_create(
            [Folder(id=10 + n, name="bridge", parent_id=n + 1) for n in range(1, depth + 2)]
        )
        for n in range(1, depth + 2):
            Folder._base_manager.filter(pk=n).update(parent_id=10 + n)
        tuples = [item for item in tuples if item.relation != "sparent"]
    local.write_relationships(tuples)
    with evaluator_scope():
        op = read._Operation.begin(local, MEMBER, "default")
    assert op.profile is not None
    profile = op.profile - {("blog/folder", "x")} if kind == "profile" else op.profile
    op = replace(op, profile=profile)
    answers = {} if kind == "profile" else {ADMIN: kind == "yes"}
    off, _ = compiled_rows(op, Folder, even=False, answers=answers)
    on, _ = compiled_rows(op, Folder, even=True, answers=answers)
    assert on <= off
    if kind == "no":
        # The unfiltered role grants every r: base and its closure are empty.
        assert on == off == set(Folder._base_manager.values_list("pk", flat=True))
    else:
        assert depth + 3 not in on  # Removing the barrier admits this isolated row.
        assert off == on == set()


@pytest.mark.parametrize("even", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_inherited_witness_cannot_change_convergence(even, stale, settings, monkeypatch):
    """The released witness bug admitted post 4; ordinary reads return only 1 and 2."""
    settings.REBAC_DEPTH_LIMIT = 1
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    settings.REBAC_CONSTANT_ARM_REACH = False
    local = install_schema(policies.CONVERGING_WITNESS)
    Folder._base_manager.bulk_create([Folder(id=1, name="readable"), Folder(id=2, name="hidden")])
    Post._base_manager.bulk_create(
        [Post(id=n, title=str(n), folder_id=1 if n < 3 else 2) for n in range(1, 5)]
    )
    local.write_relationships(
        [
            policies.grant("blog/folder", 1, "fviewer"),
            *(policies.grant("blog/post", n, "x") for n in (1, 2, 3)),
            *(
                policies.grant("blog/post", n, "sparent", SubjectRef.of("blog/post", str(n + 1)))
                for n in (1, 2)
            ),
        ]
    )
    expected = set(Post.objects.with_actor(MEMBER).values_list("pk", flat=True))
    assert expected == {1, 2}
    original = read._constant_witnesses
    seen = []

    def forced(operation, keys, **kwargs):
        witnesses, answers = original(operation, keys, **kwargs)
        if stale and kwargs.get("inherited"):
            seen.append(keys)
            witnesses = (witnesses[0], *(True for _ in witnesses[1:]))
        return witnesses, answers

    monkeypatch.setattr(read, "_constant_witnesses", forced)
    with evaluator_scope():
        found = set(Post.objects.with_actor(MEMBER).values_list("pk", flat=True))
    assert found <= expected
    assert found == (set() if stale else expected)
    assert bool(seen) is stale


@pytest.mark.parametrize("even", [False, True])
@pytest.mark.parametrize("fact", ["profile", "no", "yes", "own", "inherited"])
def test_convergence_context_has_its_own_memo_and_suppresses_every_fact(even, fact):
    schema, _ = policies.converging_exclusion("profile", 1)
    schema = schema.replace("permission r = x + z", "permission r = x + admin->member")
    local = install_schema(schema)
    Folder._base_manager.bulk_create([Folder(id=1, name="held"), Folder(id=2, name="other")])
    local.write_relationships(
        [
            policies.grant("blog/folder", 1, "x"),
            *([policies.grant("org/role", "admin", "member")] if fact in ("no", "own") else []),
        ]
    )
    key = ("blog/folder", "r")
    compiler = Compiler(
        parse_zed(schema),
        MEMBER,
        "default",
        even_exclusion_facts=even,
        profile=frozenset() if fact == "profile" else None,
        answers={ADMIN: fact == "yes"} if fact in ("no", "yes") else {},
        fold=key if fact == "own" else None,
        witnessed=frozenset({key}) if fact == "inherited" else frozenset(),
    )
    if fact == "profile":
        # In a LOWER-root read convergence is entered beneath a negation.
        # At zero the legacy profile branch also serves UPPER point roots.
        compiler._negated = 1
    results = []
    for convergence in (0, 1, 0):
        compiler._converging = convergence
        predicate = compiler._holds(
            key, read._model_at(Folder), Bound.LOWER, {}, depth_possible=True
        )
        results.append(
            set(
                compiler.statement(Folder._base_manager.filter(predicate)).values_list(
                    "pk", flat=True
                )
            )
        )
    if fact == "profile" and not even:
        assert results == [{1}, {1}, {1}]
    else:
        assert results[0] == results[2] < results[1]
    assert results[1] == ({1, 2} if fact in ("no", "own") else {1})


def every_link_fixture(*, odd_role=False):
    schema = policies.EVERY_LINK
    if odd_role:
        schema = schema.replace(
            "permission read = viewer - collections->hidden",
            "relation auditor: org/role // rebac:const=auditor\n    relation blocked: auth/user\n    permission read = (viewer - collections->hidden) - ((auditor->member + blocked) & viewer)",
        )
    local = install_schema(schema)
    Folder._base_manager.bulk_create(
        [
            Folder(id=n, name=str(n), parent_id=n - 1 if n in (2, 3, 5, 6) else None)
            for n in range(1, 7)
        ]
    )
    Post._base_manager.bulk_create([Post(id=n, title=str(n)) for n in range(1, 6)])
    through = Post.collections.through
    through._base_manager.bulk_create(
        [
            through(post_id=post, folder_id=folder)
            for post, folders in {1: [], 2: [1], 3: [1, 3], 4: [4], 5: [3, 6]}.items()
            for folder in folders
        ]
    )
    local.write_relationships(
        [
            *(policies.grant("blog/post", n, "viewer") for n in range(1, 6)),
            policies.grant("blog/folder", 1, "fviewer"),
            policies.grant("org/role", "admin", "direct", policies.ADMIN),
            *([policies.grant("blog/post", 3, "blocked")] if odd_role else []),
        ]
    )
    return local


def test_motivating_read_shrinks_its_recursive_target(settings, monkeypatch, tmp_path):
    local = every_link_fixture()
    flattened = []
    original = Compiler._flat_self_path

    def observe(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if result is not None:
            flattened.append((args[2], self._converging))
        return result

    monkeypatch.setattr(Compiler, "_flat_self_path", observe)
    measurements = {}
    for name, even, action in (
        ("off", False, "read"),
        ("on", True, "read"),
        ("granting", True, "granting"),
    ):
        settings.REBAC_EVEN_EXCLUSION_FACTS = even
        with evaluator_scope():
            scope = read.scope_expression(
                backend=local, model=Post, action=action, actor=MEMBER, using="default"
            )
            assert scope.answers == {}  # The role hierarchy's probes fold false under this profile.
            with CaptureQueriesContext(connection) as captured:
                rows = set(Post._base_manager.filter(scope).values_list("pk", flat=True))
            assert len(captured) == 1
            op = read._Operation.begin(local, MEMBER, "default")
            kept = read._scope_statement(
                op,
                Post,
                ("blog/post", action),
                witness=scope.witness,
                inherited=scope.inherited,
                answers=scope.answers,
                even_exclusion_facts=even,
            )
        assert isinstance(kept, read._Kept)
        sql = captured[0]["sql"]
        measurements[name] = {
            "bytes": len(sql.encode()),
            "id_sets": len(kept.definitions),
            "rows": sorted(rows),
        }
        (tmp_path / f"every-link-{name}.sql").write_text(sql)
    assert measurements["off"]["rows"] == measurements["on"]["rows"] == [1, 2, 3]
    assert measurements["granting"]["rows"] == [2, 3, 5]
    assert measurements["on"]["bytes"] < measurements["off"]["bytes"]
    # The universal-link wrapper may cost one more granting-sized predicate and 2 KiB.
    assert measurements["on"]["bytes"] <= 2 * measurements["granting"]["bytes"] + 2048
    assert measurements["on"]["id_sets"] < measurements["off"]["id_sets"]
    assert (Bound.LOWER, 0) in flattened
    (tmp_path / "every-link-measurements.json").write_text(
        json.dumps(measurements, sort_keys=True, indent=2) + "\n"
    )


@pytest.mark.parametrize(
    "fact", ["all-no", "all-yes", "random", "empty", "half", "extra", "witness-yes", "witness-no"]
)
@pytest.mark.parametrize("holds", [False, True])
def test_every_link_arbitrary_facts_only_narrow(fact, holds):
    local = every_link_fixture(odd_role=True)
    if holds:
        local.write_relationships([policies.grant("org/role", "staff", "direct")])
    with evaluator_scope():
        op = read._Operation.begin(local, MEMBER, "default")
    assert op.profile is not None
    questions = set()
    pending = [
        (definition, permission.expression)
        for definition in op.policy.schema.definitions
        for permission in definition.permissions
    ]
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
    assert questions == {ADMIN, STAFF, ("org/role", "member", "auditor")}
    rng = random.Random(27)
    answers = (
        {question: rng.choice([False, True]) for question in sorted(questions)}
        if fact == "random"
        else {question: fact == "all-yes" for question in sorted(questions)}
        if fact in ("all-no", "all-yes")
        else {}
    )
    profile = op.profile
    if fact == "empty":
        profile = frozenset()
    elif fact == "half":
        profile = frozenset(sorted(profile)[::2])
    elif fact == "extra":
        profile |= {("blog/folder", "feditor"), ("org/role", "direct")}
    op = replace(op, profile=profile)
    witnessed = frozenset({("blog/folder", "shared")}) if fact == "witness-yes" else frozenset()
    fold = ("blog/folder", "shared") if fact == "witness-no" else None
    off, _ = compiled_rows(op, Post, even=False, answers=answers, witnessed=witnessed, fold=fold)
    on, _ = compiled_rows(op, Post, even=True, answers=answers, witnessed=witnessed, fold=fold)
    assert on <= off


def test_even_only_questions_cost_one_batch_and_mode_is_pinned(settings, monkeypatch):
    local = every_link_fixture()
    settings.REBAC_ACTOR_PROFILES = False
    original = read.Compiler
    modes = []

    def observed(*args, **kwargs):
        modes.append(kwargs.get("even_exclusion_facts", False))
        return original(*args, **kwargs)

    monkeypatch.setattr(read, "Compiler", observed)
    prepared = []
    for even in (False, True):
        settings.REBAC_EVEN_EXCLUSION_FACTS = even
        with evaluator_scope(), CaptureQueriesContext(connection) as captured:
            scope = read.scope_expression(
                backend=local, model=Post, action="read", actor=MEMBER, using="default"
            )
        prepared.append(scope)
        assert len(captured) == int(even)
        assert scope.answers == ({ADMIN: False, STAFF: False} if even else {})
    assert modes and not any(modes)  # All preparation compilers stay in their original mode.
    settings.REBAC_EVEN_EXCLUSION_FACTS = False
    for even, scope in zip((False, True), prepared, strict=True):
        modes.clear()
        with CaptureQueriesContext(connection) as rendering:
            Post._base_manager.filter(scope).query.sql_with_params()
        assert not rendering and scope.even_exclusion_facts is even
        assert modes == [even]
    assert prepared[0].operation is prepared[1].operation is None


def test_empty_answers_still_discriminate_the_scope_key(settings):
    local = every_link_fixture()
    op = read._Operation.begin(local, MEMBER, "default", use_profile=False)
    off = read._scope_statement(op, Post, ("blog/post", "read"))
    on = read._scope_statement(op, Post, ("blog/post", "read"), even_exclusion_facts=True)
    assert off is not on
    key = (*op.shape, "scope", Post._meta.label_lower, ("blog/post", "read"), False, (), None)
    assert read._statements[key] is off
    assert read._statements[(*key, "even_exclusion_facts")] is on
    settings.REBAC_EVEN_EXCLUSION_FACTS = True
    assert read._Operation.begin(local, MEMBER, "default", use_profile=False).shape == op.shape


def test_discovery_keeps_polarity_and_decided_arm_pruning():
    schema = policies.EVERY_LINK.replace(
        "permission read = viewer - collections->hidden",
        "permission read = collections->record_read + (viewer - collections->hidden)",
    )
    program = read.CompileProgram.build(parse_zed(schema))
    root = ("blog/post", "read")
    compiler = Compiler(program.schema, MEMBER, "default", program=program)
    decided = {
        ("blog/folder", "record_read"): compiler.constant_arms(("blog/folder", "record_read"))
    }
    # Its positive occurrence uses the constant arms; the occurrence reached
    # through hidden is still visited at its own polarity and reaches both roles.
    off = program.constant_questions(root, decided=decided)
    on = program.constant_questions(root, decided=decided, even_exclusion_facts=True)
    assert off == on == (ADMIN, STAFF)
    only_even = read.CompileProgram.build(parse_zed(policies.EVERY_LINK))
    assert only_even.constant_questions(root) == ()
    assert only_even.constant_questions(root, even_exclusion_facts=True) == (ADMIN, STAFF)
    assert only_even.constant_questions(root) == ()  # Opposite mode cannot reuse the memo.


@pytest.mark.parametrize("depth", [1, 2, 3, 4])
def test_discovery_counts_policy_polarity_through_boolean_wrappers(depth):
    schema, _, _ = policies.nested_exclusions(depth - 1)
    program = read.CompileProgram.build(parse_zed(schema))
    root = ("scope/thread", "read")
    assert program.constant_questions(root) == ()
    expected = (("scope/role", "member", "admin"), ("scope/role", "member", "staff"))
    assert program.constant_questions(root, even_exclusion_facts=True) == (
        expected if depth % 2 == 0 else ()
    )


def test_decided_key_prunes_only_its_positive_occurrence():
    schema, _, _ = policies.nested_exclusions(0)
    schema = schema.replace(
        "permission read = authenticated",
        "permission read = selected - selected\n    permission selected = admin->member + inner\n    permission inner = authenticated",
        1,
    )
    program = read.CompileProgram.build(parse_zed(schema))
    compiler = Compiler(program.schema, MEMBER, "default", program=program)
    key = ("scope/thread", "selected")
    decided = {key: compiler.constant_arms(key)}
    assert decided[key]
    # A decided occurrence at LOWER may omit inner; an UPPER occurrence must
    # walk it, and its own exclusions can bring staff back to positive polarity.
    assert program.constant_questions(("scope/thread", "read"), decided=decided) == (
        ("scope/role", "member", "admin"),
    )
    assert program.constant_questions(
        ("scope/thread", "read"), decided=decided, even_exclusion_facts=True
    ) == (("scope/role", "member", "admin"), ("scope/role", "member", "staff"))


@pytest.mark.parametrize("even", [False, True])
def test_model_surfaces_and_embeddings_agree(even, settings):
    local = every_link_fixture()
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    with evaluator_scope():
        scoped = Post.objects.with_actor(MEMBER).scoped()
        assert set(scoped.values_list("pk", flat=True)) == {1, 2, 3}
        assert set(
            Post._base_manager.filter(Exists(scoped.filter(pk=OuterRef("pk")))).values_list(
                "pk", flat=True
            )
        ) == {1, 2, 3}
        assert set(
            Post._base_manager.filter(pk__in=Subquery(scoped.values("pk"))).values_list(
                "pk", flat=True
            )
        ) == {1, 2, 3}
        condition = permission_expression(Post, "read", actor=MEMBER)
        assert set(Post._base_manager.filter(condition).values_list("pk", flat=True)) == {1, 2, 3}
        assert set(
            local.held(
                subject=MEMBER,
                action="read",
                resource_type="blog/post",
                ids=["1", "2", "3", "4", "5"],
            )
        ) == {"1", "2", "3"}
        assert local.held_many(
            subject=MEMBER,
            actions=["read", "granting"],
            resource_type="blog/post",
            ids=["1", "2", "3", "4", "5"],
        ) == {"read": {"1", "2", "3"}, "granting": {"2", "3", "5"}}
        assert set(local.accessible(subject=MEMBER, action="read", resource_type="blog/post")) == {
            "1",
            "2",
            "3",
        }


def test_point_compilers_keep_the_original_mode_and_upper_roots_are_refused(settings, monkeypatch):
    local = every_link_fixture()
    settings.REBAC_EVEN_EXCLUSION_FACTS = True
    original = read.Compiler
    modes = []

    def observed(*args, **kwargs):
        modes.append(kwargs.get("even_exclusion_facts", False))
        return original(*args, **kwargs)

    monkeypatch.setattr(read, "Compiler", observed)
    local.check_access(subject=MEMBER, action="read", resource=ObjectRef("blog/post", "1"))
    assert modes and not any(modes)
    compiler = Compiler(
        parse_zed(policies.EVERY_LINK), MEMBER, "default", even_exclusion_facts=True
    )
    with pytest.raises(AssertionError):
        compiler.holds(("blog/post", "read"), read._model_at(Post), Bound.UPPER)


@pytest.mark.parametrize("even", [False, True])
def test_negation_does_not_correlate_a_bare_marker(even, monkeypatch):
    schema = parse_zed(policies.EVERY_LINK)
    compiler = Compiler(schema, MEMBER, "default", even_exclusion_facts=even)
    definition = schema.get_definition("blog/folder")
    permission = schema.get_permission("blog/folder", "hidden")
    assert permission is not None and definition is not None
    monkeypatch.setattr(compiler, "_expression", lambda *args, **kwargs: _BOUND)
    # Both row and wire identity branches must use the same marker truth rule.
    for at in (read._model_at(Folder), At("blog/folder", Value("1"), None, False)):
        assert (
            compiler._negation(
                definition, permission.expression.right, at, Bound.UPPER, {}, depth_possible=True
            )
            is _TRUE
        )


def test_every_link_scope_has_no_bare_correlated_marker(monkeypatch):
    every_link_fixture()
    local = install_schema(
        policies.EVERY_LINK.replace(
            "permission record_read = tree + shared", "permission record_read = admin->member"
        )
    )
    op = read._Operation.begin(local, MEMBER, "default", use_profile=False)

    class MarkerVendor:
        vendor = "postgresql"

        def __getattr__(self, name):
            return getattr(connection, name)

    # Change only marker generation. Django still renders and executes on the
    # real vendor, so this shape test also exercises the ordinary SQLite suite.
    monkeypatch.setattr(predicate, "connections", {"default": MarkerVendor()})
    key = ("blog/post", "read")
    scope = read._Scope(
        local,
        Post,
        "read",
        MEMBER,
        "default",
        op.policy,
        op.verdicts(key),
        answers={ADMIN: False},
        even_exclusion_facts=True,
    )
    scope.operation = op
    query = Post._base_manager.filter(scope).values_list("pk", flat=True)
    sql = str(query.query)
    assert "NOT (EXISTS" in sql  # The every-link anti-join is still present.
    assert "(SELECT FALSE)" not in sql  # Its sole marker was a bare negated predicate.
    assert set(query) == {1}


@pytest.mark.parametrize("answer", [False, True], ids=["stale-no", "stale-yes"])
def test_odd_only_role_needs_the_lower_bound_guard(answer):
    """A stale yes must not drop v2 inside the excluded union; a no must not drop admin."""
    local = install_schema(policies.ODD_ROLE_EXCLUSION)
    Folder._base_manager.bulk_create([Folder(id=n, name=str(n)) for n in range(1, 5)])
    local.write_relationships(
        [
            *(policies.grant("blog/folder", n, "viewer") for n in (1, 2, 3, 4)),
            *(policies.grant("blog/folder", n, "v2") for n in (1, 2)),
            *(policies.grant("blog/folder", n, "v1") for n in (2, 3)),
            *([policies.grant("org/role", "admin", "member")] if not answer else []),
        ]
    )
    op = read._Operation.begin(local, MEMBER, "default", use_profile=False)
    assert (
        op.policy.program.constant_questions(("blog/folder", "read"), even_exclusion_facts=True)
        == ()
    )
    off, _ = compiled_rows(op, Folder, even=False, answers={ADMIN: answer})
    on, _ = compiled_rows(op, Folder, even=True, answers={ADMIN: answer})
    assert off == on == ({1, 3, 4} if answer else {1, 4})


@pytest.mark.parametrize("depth", [2, 4])
@pytest.mark.parametrize("fact", ["no", "yes", "profile"])
def test_stale_facts_at_even_depth_really_lose_rows(depth, fact):
    expression = "(admin->member + v2) & v1"
    for _ in range(depth):
        expression = f"authenticated - ({expression})"
    schema = policies.ODD_ROLE_EXCLUSION.replace("viewer - ((admin->member + v2) & v1)", expression)
    local = install_schema(schema)
    Folder._base_manager.bulk_create([Folder(id=n, name=str(n)) for n in range(1, 5)])
    local.write_relationships(
        [
            *(policies.grant("blog/folder", n, "v1") for n in range(1, 5)),
            *(
                [policies.grant("org/role", "admin", "member")]
                if fact == "no"
                else [policies.grant("blog/folder", n, "v2") for n in range(1, 5)]
            ),
        ]
    )
    op = read._Operation.begin(local, MEMBER, "default", use_profile=False)
    truth, _ = compiled_rows(op, Folder, even=False)
    answers = {ADMIN: fact == "yes"} if fact != "profile" else {}
    if fact == "profile":
        op = replace(op, profile=frozenset({("blog/folder", "v1")}))
    off, _ = compiled_rows(op, Folder, even=False, answers=answers)
    on, _ = compiled_rows(op, Folder, even=True, answers=answers)
    assert truth == off == {1, 2, 3, 4}
    assert on == set() < off


@pytest.mark.parametrize("holds_viewer", [False, True])
def test_point_check_keeps_0412_statements_with_setting_off(
    settings, monkeypatch, tmp_path, holds_viewer
):
    settings.REBAC_EVEN_EXCLUSION_FACTS = False
    settings.REBAC_ACTOR_PROFILES = True
    settings.REBAC_DEPTH_LIMIT = 2
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 3, tzinfo=UTC))
    local = install_schema(policies.POINT_PROFILE)
    Folder._base_manager.bulk_create(
        [Folder(id=n, name=str(n), parent_id=n - 1 if n > 1 else None) for n in range(1, 6)]
    )
    local.write_relationships(
        [
            *(
                policies.grant(
                    "blog/folder", n, "sparent", SubjectRef.of("blog/folder", str(n - 1))
                )
                for n in range(2, 6)
            ),
            *([policies.grant("blog/folder", 9, "viewer")] if holds_viewer else []),
            policies.grant("auth/group", "g", "member"),
        ]
    )
    statements = []
    for legacy in (False, True):
        with monkeypatch.context() as patch:
            if legacy:
                # 0.41.2 has no convergence condition at either profile site.
                # Recreate that placement in memory, without changing the
                # predicates or hand-writing any expected permission SQL.
                for name in ("_stored_relation", "_left_out"):
                    original = getattr(Compiler, name)

                    def legacy_profile(self, *args, _original=original, **kwargs):
                        converging, self._converging = self._converging, 0
                        try:
                            return _original(self, *args, **kwargs)
                        finally:
                            self._converging = converging

                    patch.setattr(Compiler, name, legacy_profile)
            read.reset()
            with evaluator_scope():
                local.check_access(
                    subject=MEMBER, action="read", resource=ObjectRef("blog/folder", "1")
                )
                with CaptureQueriesContext(connection) as captured:
                    decision = local.check_access(
                        subject=MEMBER, action="read", resource=ObjectRef("blog/folder", "3")
                    )
                assert not decision.allowed
            statements.append([query["sql"] for query in captured.captured_queries])
    assert statements[0] == statements[1]  # Exact text and count, not just the decision or length.
    if not holds_viewer:
        assert len(statements[0]) == 1
        assert "rebac_profile" in statements[0][0]
    (tmp_path / "point-profile-statements.json").write_text(
        json.dumps(
            {
                "vendor": connection.vendor,
                "storage": settings.REBAC_LOCAL_BACKEND_STORAGE,
                "holds_unrelated_viewer": holds_viewer,
                "bytes": [len(sql.encode()) for sql in statements[0]],
                "statements": statements[0],
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
