"""Proposal 0030. Only a statement carrying a lowered scope may change."""

import ast
import json
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path

import pytest
from django.core.checks import run_checks
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from django.db.models import Count, Exists, F, OuterRef, Q
from django.db.models.signals import pre_save
from django.test import override_settings

import rebac
from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectIdentity,
    SubjectRef,
    actor_context,
    app_settings,
    backend,
    evaluator_scope,
    permission_expression,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.compile import ctes
from rebac.rowscope import explain
from rebac.testing import count_scopes
from spec.app.models import CodedFolder, Doc, Folder, WriteChild, WritePost
from spec.security import security_world

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.contract("KEYS.origin")]
ACTOR = SubjectRef.of("auth/user", "1")
READER = SubjectRef.of("auth/user", "2")
DOC = "spec/doc"
FOLDER = "spec/folder"
CHILD = "writes/child"
SCHEMA = """
definition auth/user {}
definition spec/role {
    relation member: auth/user
}
definition spec/folder {
    relation viewer: auth/user
    relation admin: spec/role // rebac:const=admin
    permission read = (viewer + admin->member)
}
definition spec/doc {
    relation viewer: auth/user
    relation folder: spec/folder // rebac:field=folder
    relation special: auth/user // rebac:const=1
    permission read = (viewer + folder->read)
    permission inspect = (special + viewer)
    permission read__label = viewer
    permission write = viewer
    permission write__label = viewer
    permission delete = viewer
}
definition spec/codedfolder {
    relation viewer: auth/user
    permission read = viewer
}
definition writes/post {
    relation viewer: auth/user
    permission read = viewer
    permission delete = viewer
}
definition writes/child {
    relation viewer: auth/user
    permission read = viewer
    permission delete = viewer
}
"""


@pytest.fixture(autouse=True)
def committed_world(settings):
    # Also run under the all-switches matrix, where the walk can answer held.
    settings.REBAC_BOUNDED_WALK = False
    settings.REBAC_CONSTANT_ARM_REACH = False
    settings.REBAC_EVEN_EXCLUSION_FACTS = False
    settings.REBAC_CHECK_ROW_SCOPE = False
    with security_world(SCHEMA):
        with system_context(reason="row scope origin fixture"):
            Folder.objects.bulk_create([Folder(pk=1), Folder(pk=2)])
            Doc.objects.bulk_create(
                [
                    Doc(pk=1, folder_id=1, label="one"),
                    Doc(pk=2, folder_id=2, parent_id=3, label="two"),
                    Doc(pk=3),
                ]
            )
            WriteChild.objects.create(id=1)
            CodedFolder.objects.create(pk=1, code=None)
        write_relationships(
            [
                RelationshipTuple(ObjectRef(DOC, "1"), "viewer", ACTOR),
                RelationshipTuple(ObjectRef(DOC, "2"), "viewer", READER),
                RelationshipTuple(ObjectRef(FOLDER, "2"), "viewer", READER),
                RelationshipTuple(ObjectRef("spec/role", "admin"), "member", ACTOR),
                RelationshipTuple(ObjectRef("writes/post", "1"), "viewer", ACTOR),
                RelationshipTuple(ObjectRef(CHILD, "1"), "viewer", ACTOR),
            ]
        )
        yield


def observed(mode, run, *, write=False):
    statements = []

    def capture(execute, sql, params, many, context):
        statements.append((sql.encode(), tuple(params or ())))
        return execute(sql, params, many, context)

    if write:
        # Each side starts outside a transaction. Give Django's nested
        # savepoints identical names and roll the fixture back after use.
        assert transaction.get_autocommit()
        transaction.clean_savepoints()
    with (
        override_settings(REBAC_ROW_SCOPE=mode),
        connection.execute_wrapper(capture),
        count_scopes(unit="spec") as counts,
        transaction.atomic() if write else nullcontext(),
    ):
        assert app_settings.REBAC_ROW_SCOPE == mode
        answer = run()
        if write:
            transaction.set_rollback(True)
    events = [json.loads(line) for line in counts.json_lines().splitlines()]
    assert (
        Counter(
            (event["resource_type"], event["action"], event["origin"], event["outcome"])
            for event in events
        )
        == counts.dispatched
    )
    for event in events:
        assert event["unit"] == "spec"
        if event["outcome"] == "lowered":
            assert all(
                arm["label"] in {"needed", "kept:unknown", "kept:witness"} for arm in event["arms"]
            )
        else:
            assert event["arms"] == []
        assert event["statement"] in {sha256(sql).hexdigest() for sql, _ in statements}
    return answer, statements, counts


def paired(run, *, write=False):
    expected, control, _ = observed(False, run, write=write)
    actual, statements, counts = observed("keys", run, write=write)
    # Every unlowered statement, including probes, retains its exact bytes and order.
    events = [json.loads(line) for line in counts.json_lines().splitlines()]
    changed = {event["statement"] for event in events if event["outcome"] == "lowered"}
    compiled = {event["statement"] for event in events if event["outcome"].startswith("compiled:")}
    for (sql, params), (original, values) in zip(statements, control, strict=True):
        digest = sha256(sql).hexdigest()
        if digest not in changed:
            assert sql == original
            # A wholly compiled statement binds the compiled mode's values. A
            # statement that also carries a lowered scope binds its own, and
            # separate audit inserts bind their own event timestamps.
            if digest in compiled:
                assert ctes._same_params(params, values)
    assert actual == expected
    return actual, counts


def scope(origin, resource=DOC, action="read", outcome=None):
    return (
        resource,
        action,
        origin,
        outcome or ("compiled:origin" if origin == "other" else "lowered"),
    )


def test_library_callers_state_their_origin():
    # Check both public boundary calls and private forwarding, including
    # the compiler functions imported directly by the backend, walk and gates.
    public = {"scoped", "scoped_for_aggregate", "queryset_filter", "held", "held_many"}
    methods = public | {"_" + name for name in public} | {"held_ids"}
    root = Path(rebac.__file__).parent
    missing = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        sweep_public_measurements = set()
        if path == root / "testing.py":
            # The sweep measures the public APIs as an application calls them.
            # Its fault tests patch those methods, which supply the candidates
            # origin themselves. Only these two calls are exempt from forwarding.
            sweep = next(
                node
                for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == "_Sweep"
            )
            answers = next(
                node
                for node in sweep.body
                if isinstance(node, ast.FunctionDef) and node.name == "answers"
            )
            calls = {
                ast.unparse(node): node for node in ast.walk(answers) if isinstance(node, ast.Call)
            }
            sweep_public_measurements = {
                calls["self.active.held(action=action, **candidates)"],
                calls["self.active.held_many(actions=(action,), **candidates)"],
            }
        # A local function named held() in the witness code is unrelated.
        functions = {"_held"} | {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name in methods
        }
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or call in sweep_public_measurements:
                continue
            target = call.func
            boundary = (isinstance(target, ast.Attribute) and target.attr in methods) or (
                isinstance(target, ast.Name) and target.id in functions
            )
            if boundary and not any(keyword.arg == "origin" for keyword in call.keywords):
                missing.append(f"{path.relative_to(root)}:{call.lineno} {ast.unparse(target)}")
    assert not missing


@pytest.mark.parametrize(("model", "resource"), [(Doc, DOC), (WriteChild, CHILD)])
@pytest.mark.parametrize("method", ["list", "iterator", "count", "exists", "aggregate"])
def test_terminal_read(model, resource, method):
    def run():
        rows = model.objects.with_actor(ACTOR)
        if method == "aggregate":
            return rows.aggregate(total=Count("pk"))
        if method in ("count", "exists"):
            return getattr(rows, method)()
        return sorted(row.pk for row in (rows.iterator() if method == "iterator" else rows))

    ids = [1, 2] if model is Doc else [1]
    answer, counts = paired(run)
    assert answer == {"count": len(ids), "exists": True, "aggregate": {"total": len(ids)}}.get(
        method, ids
    )
    assert counts.dispatched == {scope("root", resource): 1}
    assert not counts.rendered_not_sent


@pytest.mark.parametrize("method", ["held", "held_many", "check_access"])
def test_candidates(method, settings):
    settings.REBAC_CHECK_ROW_SCOPE = True

    def run():
        with evaluator_scope():
            if method == "check_access":
                # The folder's administrator is an inherited witness.
                return (
                    backend()
                    .check_access(subject=ACTOR, action="read", resource=ObjectRef(DOC, "2"))
                    .allowed
                )
            question = dict(subject=ACTOR, resource_type=DOC, ids=["1", "2", "3"])
            if method == "held":
                return backend().held(action="read", **question)
            return backend().held_many(actions=["read", "write"], **question)

    answer, counts = paired(run)
    # The folder administrator's witness covers the read inside the scope:
    # doc 3, with no folder, too (CONS.covered-read-scope). Other actions and
    # a single check keep the exact policy.
    assert (
        answer
        == {
            "held": {"1", "2", "3"},
            "held_many": {"read": {"1", "2", "3"}, "write": {"1"}},
            "check_access": True,
        }[method]
    )
    covered = "covered" if method != "check_access" else None
    expected = {scope("candidates", outcome=covered): 1}
    if method == "held_many":
        expected[scope("candidates", action="write", outcome="lowered")] = 1
    assert counts.dispatched == expected
    assert not counts.no_scope


@pytest.mark.parametrize("use", ["in", "exclude", "exists", "union", "difference", "reused"])
def test_embedded_operand(use):
    def run():
        inner = Doc.objects.with_actor(ACTOR).values_list("pk", flat=True)
        outer = Doc._base_manager.all()
        if use in ("union", "difference"):
            return sorted(getattr(inner, use)(inner.filter(pk=2)))
        if use == "reused":
            assert sorted(inner) == [1, 2]
            # Retain the actual evaluated Query, including its root decision.
            outer = outer.filter(pk__in=inner.query)
        elif use == "exists":
            outer = outer.filter(Exists(inner.filter(pk=OuterRef("pk"))))
        elif use == "exclude":
            outer = outer.exclude(pk__in=inner)
        else:
            outer = outer.filter(pk__in=inner)
        return sorted(outer.values_list("pk", flat=True))

    answer, counts = paired(run)
    assert answer == {"exclude": [3], "difference": [1]}.get(use, [1, 2])
    expected = {scope("embedded"): 2 if use in ("union", "difference") else 1}
    if use == "reused":
        expected[scope("root")] = 1
    assert counts.dispatched == expected


@pytest.mark.parametrize("method", ["scoped", "scoped_for_aggregate", "queryset_filter"])
def test_prepared_read(method):
    def run():
        if method == "queryset_filter":
            selection = backend().queryset_filter(
                model=Doc, subject=ACTOR, action="read", using="default"
            )
            rows = Doc._base_manager.filter(selection)
        else:
            rows = getattr(Doc.objects.with_actor(ACTOR), method)()
        return sorted(row.pk for row in rows)

    answer, counts = paired(run)
    assert answer == [1, 2]
    assert counts.dispatched == {scope("embedded"): 1}


@pytest.mark.parametrize(
    ("model", "owner", "resource"),
    [(Doc, Doc, DOC), (WriteChild, WriteChild, CHILD), (WriteChild, WritePost, "writes/post")],
)
def test_permission_projection(model, owner, resource):
    def run():
        projected = permission_expression(owner, "read", actor=ACTOR)
        return list(model._base_manager.order_by("pk").values_list(projected, flat=True))

    answer, counts = paired(run)
    assert answer == ([True, True, False] if model is Doc else [True])
    assert counts.dispatched == {scope("other", resource): 1}


def test_field_projection():
    def run():
        rows = Doc.objects.with_actor(ACTOR)
        return list(rows.order_by("pk").values_list(rows.readable("label"), flat=True))

    answer, counts = paired(run)
    assert answer == ["one", None]
    assert counts.dispatched == {scope("root"): 1, scope("other", action="read__label"): 1}


@pytest.mark.parametrize(("evaluate", "reuse"), [(False, False), (True, False), (True, True)])
def test_joined_row_and_field_gates(settings, evaluate, reuse):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = reuse

    def run():
        with evaluator_scope() if evaluate else nullcontext():
            row = (
                Doc.objects.with_actor(READER)
                .on_field_deny("redact")
                .rebac_select_related("folder")
                .get(pk=2)
            )
            return row.folder.pk, row.label

    answer, counts = paired(run)
    assert answer == (2, "two")
    assert counts.dispatched == {
        scope("root"): 1,
        scope("other", FOLDER): 1,
        scope("other", action="read__label"): 1,
    }
    assert not counts.no_scope


@pytest.mark.parametrize("gate", ["joined", "field"])
def test_candidate_miss_cannot_decide_admission(settings, gate):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = True
    # The administrator's covered read admits doc 3 (CONS.covered-read-scope),
    # so the joined miss asks as the plain reader of doc 2.
    actor, action, identity = (
        (READER, "read", "3") if gate == "joined" else (ACTOR, "read__label", "2")
    )

    def run():
        with evaluator_scope():
            question = dict(subject=actor, resource_type=DOC, ids=[identity])
            assert backend().held(action=action, **question) == set()
            assert backend().held_many(actions=[action], **question) == {action: set()}
            # The first gate must ask for itself. Only its own result can
            # supply the second refusal or redaction.
            for _ in range(2):
                rows = Doc.objects.with_actor(actor)
                if gate == "joined":
                    with pytest.raises(PermissionDenied, match="outside actor scope"):
                        rows.rebac_select_related("parent").get(pk=2)
                else:
                    assert rows.on_field_deny("redact").get(pk=2).label is None

    _, counts = paired(run)
    assert counts.dispatched == {
        scope("root", outcome="covered" if actor == ACTOR else None): 2,
        scope("candidates", action=action): 1,
        scope("other", action=action): 1,
    }
    assert counts.no_scope == {
        (DOC, action, "candidates", "evaluator-hit"): 1,
        (DOC, action, "other", "evaluator-hit"): 1,
    }


def test_row_subject():
    def run():
        # The first row names the fixed subject, the second uses the generic
        # branch and the third has a NULL subject. Both branches render.
        subject = SubjectIdentity("auth/user", F("folder_id"))
        projected = permission_expression(Doc, "inspect", actor=subject)
        return list(Doc._base_manager.order_by("pk").values_list(projected, flat=True))

    answer, counts = paired(run)
    assert answer == [True, True, False]
    assert counts.dispatched == {scope("other", action="inspect"): 2}


def test_null_resource(settings):
    settings.REBAC_RESOURCE_ID_ATTR = "code"

    def run():
        subject = SubjectIdentity("auth/user", F("pk"))
        projected = permission_expression(CodedFolder, "read", actor=subject)
        return list(CodedFolder._base_manager.values_list(projected, flat=True))

    answer, counts = paired(run)
    assert answer == [False]
    assert counts.dispatched == {scope("other", "spec/codedfolder"): 1}


def test_enumeration_and_subject_lookup():
    answer, counts = paired(
        lambda: set(backend().accessible(subject=ACTOR, action="write", resource_type=DOC))
    )
    assert answer == {"1"}
    assert counts.dispatched == {scope("other", action="write"): 1}
    subjects, points = paired(
        lambda: list(
            backend().lookup_subjects(
                resource=ObjectRef(DOC, "1"), action="write", subject_type="auth/user"
            )
        )
    )
    assert subjects == [ACTOR]
    assert not points.dispatched
    assert points.no_scope == {(DOC, "write", "other", "point"): 1}


@pytest.mark.parametrize("method", ["update", "delete", "bulk_update"])
def test_write_selection_and_admission(method):
    def run():
        rows = Doc.objects.with_actor(ACTOR).filter(pk=1).scoped()
        if method == "delete":
            return rows.delete()[1][Doc._meta.label]
        if method == "bulk_update":
            return rows.bulk_update([Doc(pk=1, label="updated")], ["label"])
        return rows.update(label="updated")

    answer, counts = paired(run, write=True)
    assert answer == 1
    assert scope("other") in counts.dispatched
    assert scope("other", action="delete" if method == "delete" else "write") in counts.dispatched
    assert all(key[2:] == ("other", "compiled:origin") for key in counts.dispatched)


@pytest.mark.parametrize("walk", [False, "decide"])
def test_bulk_action_and_field_gates(settings, walk):
    settings.REBAC_BOUNDED_WALK = walk

    def run():
        rows = Doc.objects.with_actor(ACTOR).on_field_deny("redact").filter(pk=1)
        return rows.update(label=F("label"))

    answer, counts = paired(run, write=True)
    assert answer == 1
    assert scope("other") in counts.dispatched
    assert all(key[2:] == ("other", "compiled:origin") for key in counts.dispatched)
    # The walk answers before the compiler can see the model write.
    for action in ("write", "write__label", "read__label"):
        if walk:
            assert counts.no_scope[DOC, action, "other", "walk"] == 1
        else:
            assert counts.dispatched[scope("other", action=action)] == 1


@pytest.mark.parametrize("walk", [False, "decide"])
def test_cascaded_delete_admission(settings, walk):
    settings.REBAC_BOUNDED_WALK = walk

    def run():
        _, deleted = WritePost.objects.with_actor(ACTOR).filter(pk=1).delete()
        return deleted[WriteChild._meta.label]

    answer, counts = paired(run, write=True)
    assert answer == 1
    assert all(key[2:] == ("other", "compiled:origin") for key in counts.dispatched)
    if walk:
        assert counts.no_scope[CHILD, "delete", "other", "walk"] == 1
    else:
        assert counts.dispatched[scope("other", CHILD, "delete")] == 1


def test_render_during_model_write():
    def run():
        prepared = Doc.objects.with_actor(ACTOR).scoped()
        row = Doc._base_manager.get(pk=1)
        row.label = "updated"

        def read_inside_save(**kwargs):
            assert prepared.count() == 2

        pre_save.connect(read_inside_save, sender=Doc)
        try:
            with actor_context(ACTOR):
                row.save(update_fields=["label"])
        finally:
            pre_save.disconnect(read_inside_save, sender=Doc)

    _, counts = paired(run, write=True)
    assert scope("other") in counts.dispatched
    assert all(key[2:] == ("other", "compiled:origin") for key in counts.dispatched)


def test_unspecified_purpose():
    # The public queryset_filter always states a purpose. Exercise the
    # preparation default directly for a caller that supplies none.
    from rebac.compile.read import scope_expression

    def run():
        selection = scope_expression(
            backend=backend(), model=Doc, action="read", actor=ACTOR, using="default"
        )
        return Doc._base_manager.filter(selection).count()

    answer, counts = paired(run)
    assert answer == 2
    assert counts.dispatched == {scope("other"): 1}


def test_compile_only_and_discarded_branch():
    def render():
        return Doc.objects.with_actor(ACTOR).query.sql_with_params()

    (control, params), sql, _ = observed(False, render)
    (actual, binds), sent, counts = observed("keys", render)
    # The folder path and its live administrator arm now lower even when
    # the caller only renders the query. Neither rendering sends SQL.
    assert len(actual.encode()) <= len(control.encode())
    assert len(binds) <= len(params)
    assert sql == sent == []
    assert counts.rendered_not_sent == {scope("embedded"): 1}
    assert not counts.dispatched

    def discarded():
        inner = Doc.objects.with_actor(ACTOR).filter(pk=OuterRef("pk"))
        return Doc._base_manager.filter((Q(Exists(inner)) & Q(pk__in=[])) | Q(pk=1)).count()

    answer, counts = paired(discarded)
    assert answer == 1
    assert counts.rendered_not_sent == {scope("embedded"): 1}
    assert not counts.dispatched


def test_identical_fragments_are_claimed_once():
    def run():
        rows = Doc.objects.with_actor(ACTOR).scoped()
        str(rows.query)
        return list(rows.values_list("pk", flat=True).order_by("pk"))

    answer, counts = paired(run)
    assert answer == [1, 2]
    assert counts.rendered_not_sent == counts.dispatched == {scope("embedded"): 1}


def test_kept_hit_and_origin_partition():
    def run():
        rows = Doc.objects.with_actor(ACTOR)
        return rows.count(), rows.count(), rows.scoped().count()

    answer, counts = paired(run)
    assert answer == (2, 2, 2)
    assert counts.dispatched == {scope("root"): 2, scope("embedded"): 1}
    # Two builds even after warming the identical control in the other mode.
    assert {"builds": 2, "hits": 1, "evictions": 0}.items() <= counts.statements.items()
    with pytest.raises(TypeError):
        counts.dispatched[scope("root")] = 0


@pytest.mark.contract(
    "COST.caches-bounded", "SET.app-settings", "SET.raise-where-read", "SET.no-string-parsing"
)
def test_kept_statement_budget():
    assert app_settings.REBAC_KEPT_STATEMENT_BYTES == 32 * 1024 * 1024
    for invalid in (0, -1, True, "1024", 1.5, None):
        with override_settings(REBAC_KEPT_STATEMENT_BYTES=invalid, REBAC_ROW_SCOPE=False):
            with pytest.raises(ImproperlyConfigured, match="REBAC_KEPT_STATEMENT_BYTES"):
                Doc.objects.with_actor(ACTOR).count()
            issues = run_checks(tags=["rebac"], databases=[])
            assert any(
                i.id == "rebac.E028" and "REBAC_KEPT_STATEMENT_BYTES" in i.msg for i in issues
            )


@pytest.mark.contract("COST.caches-bounded", "SET.schema-invalidation")
def test_statement_bytes_and_hit_recency(settings):
    settings.REBAC_ROW_SCOPE = "keys" if settings.SPEC_MECHANISMS.startswith("keys") else False
    docs = Doc.objects.with_actor(ACTOR)
    first = docs.with_action("write")
    large = docs.filter(pk__in=range(1, 129))
    last = docs.with_action("delete")
    with count_scopes() as counts:
        assert first.count() == 1
        small = counts.statements["bytes"]
        assert large.count() == 2
    budget = counts.statements["bytes"]
    assert counts.statements["entries"] == 2 and budget > 2 * small > 0

    # The two direct permissions have the same template size. Refresh the
    # first, so inserting the last evicts the larger, more recent build.
    with override_settings(REBAC_KEPT_STATEMENT_BYTES=budget), count_scopes() as measured:
        assert first.count() == last.count() == first.count() == 1
        assert measured.statements == {
            "builds": 1,
            "hits": 2,
            "evictions": 1,
            "oversized": 0,
            "entries": 2,
            "bytes": 2 * small,
        }
        assert large.count() == 2
        assert measured.statements["builds"] == measured.statements["evictions"] == 2
        assert measured.statements["bytes"] == budget
        assert first.count() == 1
        assert measured.statements["hits"] == 3
        with pytest.raises(TypeError):
            measured.statements["bytes"] = 0


@pytest.mark.contract("COST.caches-bounded", "SET.schema-invalidation")
def test_smaller_budget_evicts_on_insertion_and_reset_clears_store(settings):
    settings.REBAC_ROW_SCOPE = "keys" if settings.SPEC_MECHANISMS.startswith("keys") else False
    docs = Doc.objects.with_actor(ACTOR)
    with count_scopes() as before:
        assert docs.with_action("write").count() == 1
        budget = before.statements["bytes"]
        assert docs.count() == 2
    with override_settings(REBAC_KEPT_STATEMENT_BYTES=budget), count_scopes() as counts:
        assert docs.count() == 2
        assert counts.statements["hits"] == 1
        assert counts.statements["bytes"] == before.statements["bytes"] > budget
        assert docs.with_action("delete").count() == 1
        assert counts.statements["evictions"] == 2
        assert counts.statements["entries"] == 1 and counts.statements["bytes"] == budget
        reset_backend()
        assert counts.statements["bytes"] == counts.statements["entries"] == 0
    assert before.statements["entries"] == 2 and before.statements["bytes"] > budget


@pytest.mark.contract("COST.caches-bounded")
def test_oversized_template_runs_without_displacing_a_smaller_one(settings):
    settings.REBAC_ROW_SCOPE = "keys" if settings.SPEC_MECHANISMS.startswith("keys") else False
    docs = Doc.objects.with_actor(ACTOR)
    small = docs.with_action("write")
    with count_scopes() as initial:
        assert small.count() == 1
    budget = initial.statements["bytes"]
    with override_settings(REBAC_KEPT_STATEMENT_BYTES=budget), count_scopes() as counts:
        assert docs.count() == docs.count() == 2
        assert small.count() == 1
    assert counts.statements == {
        "builds": 2,
        "hits": 1,
        "evictions": 0,
        "oversized": 2,
        "entries": 1,
        "bytes": budget,
    }
    with override_settings(REBAC_KEPT_STATEMENT_BYTES=1), count_scopes() as refused:
        assert docs.count() == 2
    assert refused.statements["oversized"] == refused.statements["evictions"] == 1
    assert refused.statements["entries"] == refused.statements["bytes"] == 0


@pytest.mark.contract("COST.distinct-id-sets", "SEM.field-forward")
@pytest.mark.parametrize("sharing", [False, True])
def test_two_paths_share_a_projection_only_inside_their_compiler(settings, monkeypatch, sharing):
    from rebac.compile import predicate, read
    from rebac.testing import install_schema

    settings.REBAC_ACTOR_PROFILES = True
    settings.REBAC_ROW_SCOPE = False
    install_schema("""
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user
            permission read = viewer
        }
        definition spec/doc {
            relation viewer: auth/user
            relation editor: auth/user
            relation parent: spec/doc // rebac:field=parent
            relation folder: spec/folder // rebac:field=folder
            permission via = folder->read
            permission read = ((via + parent->via) + editor)
        }
    """)
    # Both profiles reach the same folder permission, once directly and
    # once via the parent. Only ACTOR holds a grant of this additional kind.
    with system_context(reason="a document that inherits from its parent"):
        Doc.objects.create(pk=4, parent_id=2)
    write_relationships(
        [
            RelationshipTuple(ObjectRef(FOLDER, "1"), "viewer", ACTOR),
            RelationshipTuple(ObjectRef(DOC, "3"), "editor", ACTOR),
        ]
    )
    resolved = []
    projections = []
    resolve = predicate._resolve_field_backing
    project = predicate.Compiler._target_ids

    def backing(definition, relation):
        resolved.append(relation.name)
        return resolve(definition, relation)

    def target(compiler, kind, action, *args):
        result = project(compiler, kind, action, *args)
        if kind == FOLDER:
            projections.append(result)
        return result

    monkeypatch.setattr(predicate, "_resolve_field_backing", backing)
    monkeypatch.setattr(predicate.Compiler, "_target_ids", target)
    if not sharing:
        monkeypatch.setattr(read._Operation, "_definitions", lambda *_: ((), (), ""))
    for actor, expected in ((ACTOR, [1, 3]), (READER, [2, 4])):
        with evaluator_scope(), count_scopes() as counts:
            docs = Doc.objects.with_actor(actor).order_by("pk")
            assert list(docs.values_list("pk", flat=True)) == expected
        assert counts.statements["builds"]
        assert sorted(resolved) == ["folder", "parent"]
    if sharing:
        # The second compiler imports the folder, then the whole parent
        # projection. The latter no longer descends to the folder at all.
        first, again, second = projections
        assert first is again and first is not second
        assert counts.definitions["hits"] == 2
    else:
        first, again, second, repeated = projections
        assert first is again and second is repeated and first is not second


def test_point_and_scoped_witness(settings):
    settings.REBAC_CHECK_ROW_SCOPE = True

    def run():
        with evaluator_scope() as evaluator:
            before = evaluator.stats()
            question = dict(subject=ACTOR, action="read", resource=ObjectRef(FOLDER, "1"))
            assert evaluator.check(backend(), **question).allowed
            assert evaluator.check(backend(), **question).allowed
            answer = Folder.objects.with_actor(ACTOR).count()
            after = evaluator.stats()
            assert after["scope_dispatched"] - before["scope_dispatched"] == 1
            assert after["scope_rendered_not_sent"] == 0
            assert after["scope_no_scope"] - before["scope_no_scope"] == 2
            assert after["statement_builds"] + after["statement_hits"] > 0
            assert after["statement_entries"] > 0 and after["statement_bytes"] > 0
            assert after["statement_oversized"] == 0
            return answer

    answer, counts = paired(run)
    assert answer == 2
    assert counts.dispatched == {scope("root", FOLDER, outcome="covered"): 1}
    assert counts.no_scope == {
        (FOLDER, "read", "other", "witness"): 1,
        (FOLDER, "read", "other", "evaluator-hit"): 1,
    }
    with evaluator_scope() as evaluator:
        assert "scope_dispatched" not in evaluator.stats()


def test_structural_delivery(settings):
    settings.REBAC_STRUCTURAL_PREFETCH = True

    def run():
        parents = Folder.objects.with_actor(ACTOR).prefetch_related("doc_set")
        return sorted(row.pk for parent in parents for row in parent.doc_set.all())

    answer, counts = paired(run)
    assert answer == [1, 2]
    assert counts.dispatched == {scope("root", FOLDER): 1}
    assert counts.no_scope == {(DOC, "read", "root", "structural"): 1}


@pytest.mark.parametrize("method", ["held", "held_many"])
def test_walk(settings, method):
    settings.REBAC_BOUNDED_WALK = "decide"

    def run():
        question = dict(subject=ACTOR, resource_type=DOC, ids=["1", "2"])
        if method == "held":
            return backend().held(action="write", **question)
        return backend().held_many(actions=["write"], **question)["write"]

    answer, counts = paired(run)
    assert answer == {"1"}
    assert counts.no_scope == {(DOC, "write", "candidates", "walk"): 1}
    assert not counts.dispatched


@pytest.mark.parametrize("mode", [True, "always", "named"])
def test_correlated_modes(mode):
    # The existing named form recognizes In, but Django's IntegerFieldExact
    # isn't one of its exact lookup classes.
    lookup = {"pk__in": [1]} if mode == "named" else {"pk": 1}
    answer, _, counts = observed(
        mode,
        lambda: [
            row.pk for row in Doc.objects.with_actor(ACTOR).with_action("write").filter(**lookup)
        ],
    )
    assert answer == [1]
    assert counts.no_scope == {(DOC, "write", "root", "correlated"): 1}
    assert not counts.dispatched


def test_prediction(settings):
    settings.REBAC_ROW_SCOPE = "keys"
    with count_scopes() as counts:
        root = explain(Doc, ACTOR, "read")
        direct = explain(Doc, ACTOR, "write")
        other = explain(Doc, ACTOR, "read", origin="other")
    assert root["prediction"] and root["origin"] == "root" and not root["blocked"]
    assert direct["prediction"] and direct["applies"] and not direct["blocked"]
    assert other["prediction"] and other["origin"] == "other" and other["blocked"] == ["origin"]
    assert root["applies"] and not other["applies"]
    assert not counts.dispatched and not counts.rendered_not_sent and not counts.no_scope
    assert not any(counts.statements.values())
