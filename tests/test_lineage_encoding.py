"""Portable lineage ranges and the data contract that makes them safe."""

from __future__ import annotations

import copy
import io
import json
import re
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, models
from django.db.models import F, Value
from django.db.models.functions import Concat, Replace
from django.test import override_settings

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    check_new,
    permission_expression,
    sudo,
)
from rebac.backends import backend as active_backend
from rebac.backends import reset_backend
from rebac.checks import check_field_backed_relations
from rebac.field_backing import proposed_forward_relationships
from rebac.management.commands.rebac import Command
from rebac.schema import LineageEncoding, ParseError, parse_zed, render_zed
from rebac.schema.ast import backing_from_dict, backing_to_dict
from rebac.signals import BackedEdgeDenied
from rebac.testing import install_schema

from .test_lineage_backing import (
    CHILD,
    DEPTH,
    LINEAGE,
    PAIRS,
    SCHEMA,
    assert_equal_forms,
    build_forest,
    lineage_of,
    node_ref,
    user,
)
from .testapp.models import TreeChild, TreeNode, TreeProxy, TreeSpace

pytestmark = pytest.mark.django_db

ENCODING = {"kind": "fixed_width_decimal", "width": 3, "separator": "/"}
ENCODED = json.dumps({**json.loads(LINEAGE), "encoding": ENCODING}, sort_keys=True)
ENCODED_SCHEMA = SCHEMA.replace(LINEAGE, ENCODED) + CHILD
HIERARCHY_ENCODING = {**ENCODING, "width": 12}
HIERARCHY_SCHEMA = SCHEMA.replace(
    LINEAGE, json.dumps({**json.loads(LINEAGE), "encoding": HIERARCHY_ENCODING}, sort_keys=True)
)
ACTOR = SubjectRef.of("auth/user", "101")


@pytest.fixture
def backend():
    reset_backend()
    active = active_backend()
    install_schema(parse_zed(ENCODED_SCHEMA), backend=active)
    yield active
    reset_backend()


def assert_encoded_boundaries(backend):
    """The same witness runs on SQLite and in the PostgreSQL/MySQL suites."""
    with sudo(reason="encoded tree fixtures"):
        space = TreeSpace.objects.create(name="tree")
        other = TreeSpace.objects.create(name="other")
        root = TreeNode.objects.create(path="001/", space=space)
        child = TreeNode.objects.create(path="001/009/", parent=root, space=space)
        maximum = "001/" + "999/" * (TreeNode._meta.get_field("path").max_length // 4 - 1)
        deep = TreeNode.objects.create(path=maximum, parent=root, space=space)
        sibling = TreeNode.objects.create(path="001/010/", parent=root, space=space)
        stray = TreeNode.objects.create(path="001/009/", space=other)
        outside = [
            TreeNode.objects.create(path=path, space=space)
            for path in ("000/", "002/", "010/", "999/", "")
        ]
        null_root = TreeNode.objects.create(path="001/", space=None)
        null_child = TreeNode.objects.create(path="001/999/", parent=null_root, space=None)
    backend.write_relationships(
        [
            RelationshipTuple(ObjectRef("tree/node", str(node.pk)), "viewer", ACTOR)
            for node in (root, null_root)
        ]
    )
    expected = {str(node.pk) for node in (root, child, sibling, deep, null_root, null_child)}
    assert (
        set(backend.accessible(subject=ACTOR, action="lineal", resource_type="tree/node"))
        == expected
    )
    scoped = TreeNode.objects.with_actor(ACTOR).with_action("lineal")
    assert {str(pk) for pk in scoped.values_list("pk", flat=True)} == expected
    all_rows = [root, child, sibling, deep, null_root, null_child, stray, *outside]
    assert (
        backend.held(
            subject=ACTOR,
            action="lineal",
            resource_type="tree/node",
            ids=[str(row.pk) for row in all_rows],
        )
        == expected
    )
    for row in all_rows:
        assert backend.has_access(
            subject=ACTOR, action="lineal", resource=ObjectRef("tree/node", str(row.pk))
        ) is (str(row.pk) in expected)
    resolved = lineage_of(backend)
    assert set(resolved.lineage(str(deep.pk)).values_list("pk", flat=True)) == {root.pk, deep.pk}
    assert set(
        TreeNode._base_manager.filter(
            resolved.ancestors(child.path, {"space_id": space.pk})
        ).values_list("pk", flat=True)
    ) == {root.pk, child.pk}
    assert set(
        TreeNode._base_manager.filter(
            resolved.subtree(root.path, {"space_id": space.pk})
        ).values_list("pk", flat=True)
    ) == {root.pk, child.pk, sibling.pk, deep.pk}
    sql = str(
        resolved.below(TreeNode._base_manager.filter(pk=root.pk), name="tree_holders")[0].query
    ).upper()
    assert "COLLATE" not in sql
    assert ">=" in sql and "<=" in sql and "LIKE" in sql
    assert not [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"]


def test_encoded_range_prefix_boundaries_and_scopes(backend):
    assert_encoded_boundaries(backend)


def assert_encoded_forest(backend, *, depth, extra):
    """Twelve-digit, leading-slash paths agree with recursion, including preflight."""
    forest = build_forest(backend, seed=19, extra=extra, depth=depth, width=12)
    assert max(node.path.count("/") - 1 for node in forest.nodes) == depth
    assert_equal_forms(backend, forest, sample=len(forest.nodes))
    assert list(lineage_of(backend).disagreements()) == []
    definition = backend.schema().get_definition("tree/node")
    for parent in forest.nodes:
        candidate = TreeNode(parent=parent, space_id=parent.space_id)
        overlay = proposed_forward_relationships(
            candidate,
            definition,
            required_relations=frozenset({"parent", "lineage", "owner", "viewer", "banned"}),
        )
        for actor in forest.actors:
            for recursive, lineal in PAIRS:
                assert (
                    check_new(
                        subject=actor,
                        action=lineal,
                        resource_type="tree/node",
                        relationships=overlay,
                    ).allowed
                    is check_new(
                        subject=actor,
                        action=recursive,
                        resource_type="tree/node",
                        relationships=overlay,
                    ).allowed
                )


@pytest.mark.parametrize("depth,extra", [(3, 3), pytest.param(19, 24, marks=pytest.mark.slow)])
@override_settings(REBAC_DEPTH_LIMIT=DEPTH)
def test_encoded_forest_equals_parent_recursion(backend, depth, extra):
    install_schema(parse_zed(HIERARCHY_SCHEMA), backend=backend)
    assert_encoded_forest(backend, depth=depth, extra=extra)


def test_leading_slash_root_and_child_pass_writes_reads_and_diagnostics(backend):
    install_schema(parse_zed(HIERARCHY_SCHEMA), backend=backend)
    with sudo(reason="leading slash hierarchy"):
        root = TreeNode.objects.create(path="/000000000001/")
        child = TreeNode.objects.create(path="/000000000001/000000000002/", parent=root)
    backend.write_relationships([RelationshipTuple(node_ref(root), "viewer", ACTOR)])
    expected = {str(root.pk), str(child.pk)}
    assert (
        set(backend.accessible(subject=ACTOR, action="lineal", resource_type="tree/node"))
        == expected
    )
    assert (
        backend.held(subject=ACTOR, action="lineal", resource_type="tree/node", ids=expected)
        == expected
    )
    for row in (root, child):
        assert backend.check_access(subject=ACTOR, action="lineal", resource=node_ref(row)).allowed
    assert list(lineage_of(backend).disagreements()) == []
    out = io.StringIO()
    call_command("rebac", "lineage-check", "--check", stdout=out)
    assert "0 row(s) disagree" in out.getvalue()


@pytest.mark.parametrize(
    "encoded,column", [(False, "path"), (False, "space_id"), (True, "space_id")]
)
@pytest.mark.parametrize("partial", [False, True], ids=["save", "update_fields"])
def test_instance_lineage_expressions_are_refused_under_actor(backend, encoded, column, partial):
    if not encoded:
        install_schema(parse_zed(SCHEMA), backend=backend)
    with sudo(reason="expression gate fixtures"):
        alice = get_user_model().objects.create(username="alice")
        carol = get_user_model().objects.create(username="carol")
        home, other = TreeSpace.objects.create(name="home"), TreeSpace.objects.create(name="other")
        root = TreeNode.objects.create(path="/001/", space=other, owner=carol)
        child = TreeNode.objects.create(path="/001/002/", space=other, parent=root, owner=carol)
        mine = TreeNode.objects.create(
            path="/003/" if column == "path" else root.path,
            space=other if column == "path" else home,
            owner=alice,
        )
    original = getattr(mine, column)
    value = Concat(Value(""), Value(root.path)) if column == "path" else Value(other.pk)
    setattr(mine, column, value)
    save_kwargs = {"update_fields": [column]} if partial else {}
    with pytest.raises(PermissionDenied, match="backed field expression"):
        mine.with_actor(user(alice)).save(**save_kwargs)
    assert getattr(TreeNode._base_manager.get(pk=mine.pk), column) == original
    assert not backend.check_access(
        subject=user(alice), action="lineal", resource=node_ref(child)
    ).allowed
    # Omitting the expression column from update_fields does not try to write it.
    mine.name = "renamed"
    mine.with_actor(user(alice)).save(update_fields=["name"])
    # A deliberate bypass still allows an unencoded path or a scope expression.
    bypassed = TreeNode._base_manager.get(pk=mine.pk)
    setattr(bypassed, column, value)
    with sudo(reason="explicit hierarchy rewrite"):
        bypassed.save(**save_kwargs)
    assert getattr(TreeNode._base_manager.get(pk=mine.pk), column) == (
        root.path if column == "path" else other.pk
    )


@pytest.mark.parametrize("encoded", [False, True], ids=["undeclared", "encoded"])
@pytest.mark.parametrize("column", ["path", "space_id", "name"])
def test_base_manager_lineage_updates_gate_affected_rows(backend, encoded, column):
    schema = ENCODED_SCHEMA if encoded else SCHEMA
    if column == "name":
        schema = schema.replace('"space"', '"name"')
    install_schema(parse_zed(schema), backend=backend)
    with sudo(reason="base manager gate fixtures"):
        alice = get_user_model().objects.create(username="alice")
        carol = get_user_model().objects.create(username="carol")
        home, other = TreeSpace.objects.create(name="home"), TreeSpace.objects.create(name="other")
        root = TreeNode.objects.create(path="/001/", space=other, name="other", owner=carol)
        child = TreeNode.objects.create(
            path="/001/002/", space=other, name="other", parent=root, owner=carol
        )
        mine = TreeNode.objects.create(
            path="/003/" if column == "path" else root.path,
            space=home if column == "space_id" else other,
            name="home" if column == "name" else "other",
            owner=alice,
        )
    original = getattr(mine, column)
    destination = getattr(root, column)
    with actor_context(user(alice)), pytest.raises(BackedEdgeDenied):
        TreeNode._base_manager.filter(pk=mine.pk).update(**{column: destination})
    assert getattr(TreeNode._base_manager.get(pk=mine.pk), column) == original
    assert not backend.check_access(
        subject=user(alice), action="lineal", resource=node_ref(child)
    ).allowed
    # The old subtree is gated too, even when the proposed place reaches no rows.
    with sudo(reason="old subtree fixture"):
        dependent = TreeNode.objects.create(
            path=mine.path + "004/", space=mine.space, name=mine.name, owner=carol
        )
    with actor_context(user(alice)), pytest.raises(BackedEdgeDenied) as caught:
        TreeNode._base_manager.filter(pk=mine.pk).update(
            **{column: {"path": "/005/", "space_id": None, "name": "empty"}[column]}
        )
    assert caught.value.resource == node_ref(dependent)
    assert getattr(TreeNode._base_manager.get(pk=mine.pk), column) == original
    assert TreeNode._base_manager.filter(pk=dependent.pk).exists()
    with sudo(reason="explicit base manager rewrite"):
        assert TreeNode._base_manager.filter(pk=mine.pk).update(**{column: destination}) == 1


@pytest.mark.parametrize("encoded", [False, True], ids=["undeclared", "encoded"])
def test_base_manager_bulk_create_cannot_graft_an_ancestor(backend, encoded):
    if not encoded:
        install_schema(parse_zed(SCHEMA), backend=backend)
    with sudo(reason="base manager insert fixtures"):
        alice = get_user_model().objects.create(username="alice")
        carol = get_user_model().objects.create(username="carol")
        root = TreeNode.objects.create(path="/001/", owner=carol)
        child = TreeNode.objects.create(path="/001/002/", parent=root, owner=carol)
    with actor_context(user(alice)), pytest.raises(BackedEdgeDenied):
        TreeNode._base_manager.bulk_create([TreeNode(path=root.path, owner=alice)])
    assert TreeNode._base_manager.count() == 2
    assert not backend.check_access(
        subject=user(alice), action="lineal", resource=node_ref(child)
    ).allowed
    with actor_context(user(alice)):
        TreeNode._base_manager.bulk_create([TreeNode(path="/003/", owner=alice)])
    assert TreeNode._base_manager.count() == 3


@pytest.mark.parametrize("encoded,column", [(False, "path"), (True, "space_id")])
def test_base_manager_bulk_create_refuses_lineage_expressions(backend, encoded, column):
    if not encoded:
        install_schema(parse_zed(SCHEMA), backend=backend)
    with sudo(reason="base manager expression fixtures"):
        owner = get_user_model().objects.create(username="owner")
        space = TreeSpace.objects.create(name="tree")
        root = TreeNode.objects.create(path="/001/", space=space)
    candidate = TreeNode(path=root.path, space=space, owner=owner)
    setattr(candidate, column, Value(getattr(root, column)))
    with (
        actor_context(user(owner)),
        pytest.raises(PermissionDenied, match="backed field expression"),
    ):
        TreeNode._base_manager.bulk_create([candidate])
    assert TreeNode._base_manager.count() == 1


def test_undeclared_letter_paths_use_the_residual_on_all_read_surfaces(backend):
    install_schema(parse_zed(SCHEMA), backend=backend)
    with sudo(reason="generic path fixtures"):
        root = TreeNode.objects.create(path="/a/")
        child = TreeNode.objects.create(path="/a/z/", parent=root)
        sibling = TreeNode.objects.create(path="/ab/")
    backend.write_relationships(
        [RelationshipTuple(ObjectRef("tree/node", str(root.pk)), "viewer", ACTOR)]
    )
    assert set(backend.accessible(subject=ACTOR, action="lineal", resource_type="tree/node")) == {
        str(root.pk),
        str(child.pk),
    }
    expected = {str(root.pk), str(child.pk)}
    assert (
        backend.held(
            subject=ACTOR,
            action="lineal",
            resource_type="tree/node",
            ids=[str(n.pk) for n in (root, child, sibling)],
        )
        == expected
    )
    annotated = dict(
        TreeNode._base_manager.annotate(
            allowed=permission_expression(TreeNode, "lineal", actor=ACTOR)
        ).values_list("pk", "allowed")
    )
    for row in (root, child, sibling):
        allowed = str(row.pk) in expected
        assert (
            backend.check_access(subject=ACTOR, action="lineal", resource=node_ref(row)).allowed
            is allowed
        )
        assert annotated[row.pk] is allowed
    resolved = lineage_of(backend)
    assert set(resolved.lineage(str(child.pk)).values_list("pk", flat=True)) == {root.pk, child.pk}
    assert (
        not TreeNode._base_manager.filter(pk=sibling.pk)
        .filter(resolved.subtree(root.path, {"space_id": None}))
        .exists()
    )
    sql = str(
        resolved.below(TreeNode._base_manager.filter(pk=root.pk), name="tree_holders")[0].query
    ).upper()
    assert "COLLATE" not in sql and ">=" not in sql and "<=" not in sql


def test_encoding_codec_and_deterministic_rendering(backend):
    backing = lineage_of(backend).relation.backing
    assert backing.encoding == LineageEncoding(**ENCODING)
    persisted = backing_to_dict(backing)
    assert persisted["encoding"] == ENCODING
    assert backing_from_dict(json.loads(json.dumps(persisted))) == backing
    rendered = render_zed(backend.schema())
    assert render_zed(parse_zed(rendered)) == rendered
    assert "rebac:lineage" not in render_zed(backend.schema(), include_backing=False)


def test_encoding_survives_sync_and_reload_without_drift(monkeypatch, tmp_path):
    from rebac.models import SchemaRelation

    (tmp_path / "permissions.zed").write_text(ENCODED_SCHEMA, encoding="utf-8")
    monkeypatch.setattr(
        "rebac.management.commands.rebac.apps.get_app_configs",
        lambda: [SimpleNamespace(name="trees", path=str(tmp_path))],
    )
    reset_backend()
    try:
        call_command("rebac", "sync", stdout=io.StringIO())
        stored = SchemaRelation.objects.get(definition__resource_type="tree/node", name="lineage")
        assert stored.backing["encoding"] == ENCODING
        out = io.StringIO()
        call_command("rebac", "sync", "--check", stdout=out)
        assert "no drift" in out.getvalue()
        reset_backend()
        assert lineage_of(active_backend()).relation.backing.encoding == LineageEncoding(**ENCODING)
        outputs = [tmp_path / "first.zed", tmp_path / "second.zed"]
        for output in outputs:
            call_command("rebac", "build-zed", out=str(output), stdout=io.StringIO())
        assert outputs[0].read_bytes() == outputs[1].read_bytes()
        assert b"use typechecking" in outputs[0].read_bytes()
        assert b"rebac:lineage" not in outputs[0].read_bytes()
    finally:
        reset_backend()


@pytest.mark.parametrize(
    "encoding",
    [
        None,
        "decimal",
        {},
        {**ENCODING, "extra": 1},
        {**ENCODING, "kind": "letters"},
        {**ENCODING, "width": 0},
        {**ENCODING, "width": -1},
        {**ENCODING, "width": True},
        {**ENCODING, "width": 3.0},
        {**ENCODING, "width": "3"},
        {**ENCODING, "separator": "_"},
        {**ENCODING, "separator": ""},
    ],
)
def test_encoding_declaration_refuses_invalid_parameters(encoding):
    body = json.dumps({**json.loads(LINEAGE), "encoding": encoding})
    with pytest.raises(ParseError, match="encoding"):
        parse_zed(SCHEMA.replace(LINEAGE, body))


@pytest.mark.parametrize(
    "field_type,max_length",
    [
        (models.TextField, None),
        (models.TextField, 255),
        (models.CharField, None),
        (models.CharField, 0),
        (models.CharField, 3),
    ],
)
def test_encoded_range_requires_a_bounded_charfield(backend, monkeypatch, field_type, max_length):
    original = TreeNode._meta.get_field
    replacement = field_type(max_length=max_length)
    replacement.set_attributes_from_name("path")
    replacement.model = TreeNode
    monkeypatch.setattr(
        TreeNode._meta, "get_field", lambda name: replacement if name == "path" else original(name)
    )
    issues = check_field_backed_relations()
    assert any(
        issue.id == "rebac.E009" and "CharField with max_length" in issue.msg for issue in issues
    )


def test_system_check_validates_programmatic_encoding(backend):
    from dataclasses import replace

    schema = backend.schema()
    definition = schema.get_definition("tree/node")
    broken = replace(
        lineage_of(backend).relation.backing,
        encoding=LineageEncoding("fixed_width_decimal", 0, "/"),
    )
    relations = tuple(
        replace(r, backing=broken) if r.name == "lineage" else r for r in definition.relations
    )
    from rebac import SchemaError

    with pytest.raises(SchemaError, match="width"):
        backend.set_schema(
            replace(
                schema,
                definitions=tuple(
                    replace(d, relations=relations) if d.resource_type == "tree/node" else d
                    for d in schema.definitions
                ),
            )
        )


def test_numeric_collation_is_detected_by_orm_even_with_an_arbitrary_name(backend, monkeypatch):
    if connection.vendor != "sqlite":
        pytest.skip("SQLite supplies the custom collation for this diagnostic witness")
    connection.ensure_connection()

    def numeric(left, right):
        def key(value):
            return [int(part) if part.isdigit() else part for part in re.split(r"([0-9]+)", value)]

        return (key(left) > key(right)) - (key(left) < key(right))

    connection.connection.create_collation("tree_order", numeric)
    monkeypatch.setattr(TreeNode._meta.get_field("path"), "db_collation", "tree_order")
    try:
        assert any(
            issue.id == "rebac.E009" and "numeric" in issue.msg
            for issue in check_field_backed_relations(databases=["default"])
        )
    finally:
        connection.connection.create_collation("tree_order", None)


@pytest.mark.parametrize(
    "path",
    [
        "1/",
        "0001/",
        "/",
        "//001/",
        "/001//002/",
        "001",
        "001//",
        "001/a/",
        "\uff10\uff10\uff11/",
        "\u0661\u0662\u0663/",
        "001/002_",
        "999/" * 64,
        None,
    ],
)
@pytest.mark.parametrize(
    "operation", ["save", "update", "base_update", "bulk_create", "base_bulk_create"]
)
def test_encoded_writes_refuse_invalid_paths_even_under_sudo(backend, path, operation):
    with sudo(reason="encoding validation"):
        row = TreeNode.objects.create(path="001/")
        with pytest.raises(ValueError, match="lineage encoding"):
            if operation == "save":
                row.path = path
                row.save(update_fields=["path"])
            elif operation == "update":
                TreeNode.objects.filter(pk=row.pk).update(path=path)
            elif operation == "base_update":
                TreeNode._base_manager.filter(pk=row.pk).update(path=path)
            elif operation == "bulk_create":
                TreeNode.objects.bulk_create([TreeNode(path=path)])
            else:
                TreeNode._base_manager.bulk_create([TreeNode(path=path)])
        row.refresh_from_db()
        assert row.path == "001/"
        assert TreeNode._base_manager.count() == 1


@pytest.mark.parametrize("model", [TreeNode, TreeProxy, TreeChild])
def test_encoding_is_checked_on_creates_and_inherited_saves(backend, model):
    with sudo(reason="encoding validation"):
        with pytest.raises(ValueError, match="lineage encoding"):
            model(path="bad/").save()
        row = model.objects.create(path="001/")
        row.path = F("path")
        with pytest.raises(ValueError, match="lineage encoding"):
            row.save(update_fields=["path"])
        row.path = "bad/"
        # Only fields actually written participate in validation.
        row.name = "renamed"
        row.save(update_fields=["name"])
        assert TreeNode._base_manager.get(pk=row.pk).path == "001/"


@pytest.mark.parametrize("base_manager", [False, True])
def test_expression_rewrites_validate_stored_results_and_roll_back_all_rows(backend, base_manager):
    with sudo(reason="hierarchy rewrite"):
        TreeNode.objects.bulk_create([TreeNode(path="001/"), TreeNode(path="001/002/")])
        manager = TreeNode._base_manager if base_manager else TreeNode.objects
        selected = manager.filter(path__startswith="001/")
        with pytest.raises(ValueError, match="lineage encoding"):
            selected.update(path=Replace(F("path"), Value("002/"), Value("bad/")), name="changed")
        assert set(TreeNode._base_manager.values_list("path", "name")) == {
            ("001/", ""),
            ("001/002/", ""),
        }
        assert selected.update(path=Replace(F("path"), Value("001/"), Value("003/"))) == 2
        assert set(TreeNode._base_manager.values_list("path", flat=True)) == {"003/", "003/002/"}
        rows = list(manager.all())
        rows[0].path, rows[1].path = "004/", "bad/"
        with pytest.raises(ValueError, match="lineage encoding"):
            manager.bulk_update(rows, ["path"], batch_size=1)
        assert set(TreeNode._base_manager.values_list("path", flat=True)) == {"003/", "003/002/"}


@pytest.mark.parametrize(
    "path,parent", [("", False), ("001/002/", False), ("001/002/003/", True), ("bad/", False)]
)
def test_lineage_check_exits_nonzero_for_empty_stale_or_invalid_encoded_paths(
    backend, path, parent
):
    with sudo(reason="lineage diagnostics"):
        root = TreeNode.objects.create(path="001/")
        child = TreeNode.objects.create(path="001/002/", parent=root)
    # An out-of-band ORM write simulates corrupt existing data before adoption.
    models.QuerySet.update(
        TreeNode._base_manager.filter(pk=child.pk), path=path, parent_id=root.pk if parent else None
    )
    out, err = io.StringIO(), io.StringIO()
    command = Command(stdout=out, stderr=err)
    with pytest.raises(SystemExit) as caught:
        command.run_from_argv(
            ["manage.py", "rebac", "--skip-checks", "lineage-check", "--check", "--limit=0"]
        )
    assert caught.value.code == 1
    assert "1 row(s) disagree" in out.getvalue()
    assert "CommandError" in err.getvalue()


def test_lineage_check_success_exits_normally(backend):
    with sudo(reason="lineage diagnostics"):
        root = TreeNode.objects.create(path="001/")
        TreeNode.objects.create(path="001/002/", parent=root)
    out = io.StringIO()
    call_command("rebac", "lineage-check", "--check", stdout=out)
    assert "0 row(s) disagree" in out.getvalue()


@contextmanager
def path_collation(db, collation):
    """Use Django's schema editor, restoring the field and plain index afterwards."""
    original = TreeNode._meta.get_field("path")
    changed = copy.copy(original)
    changed.db_collation = collation
    with db.schema_editor() as editor:
        editor.alter_field(TreeNode, original, changed)
    old_collation = original.db_collation
    original.db_collation = collation
    try:
        yield
    finally:
        original.db_collation = old_collation
        with db.schema_editor() as editor:
            editor.alter_field(TreeNode, changed, original)


@pytest.mark.django_db(transaction=True)
def test_sqlite_encoded_range_under_nocase_collation(backend):
    if connection.vendor != "sqlite":
        pytest.skip("SQLite's built-in case-folding collation")
    with path_collation(connection, "nocase"):
        assert_encoded_boundaries(backend)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("collation", ["C", "und-x-icu"])
def test_postgresql_encoded_range_under_column_collations(backend, collation):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL collation contract; run in tier 2")
    with path_collation(connection, collation):
        assert_encoded_boundaries(backend)


def test_unenforced_lineage_reads_are_open_but_encoding_still_constrains_writes(settings):
    from django.db.models import Value

    from .testapp.models import TreeNode

    settings.REBAC_ENABLED = False
    local = active_backend()
    install_schema(parse_zed(ENCODED_SCHEMA), backend=local)
    row = TreeNode.objects.create(path="001/")
    assert TreeNode.objects.count() == 1
    assert local.has_access(
        subject=SubjectRef.of("auth/user", "outsider"),
        action="read",
        resource=ObjectRef("tree/node", str(row.pk)),
    )
    with pytest.raises(ValueError, match="lineage encoding"):
        TreeNode.objects.filter(pk=row.pk).update(path="bad/")
    row.space_id = Value(None)
    row.save(update_fields=["space_id"])
    TreeNode._base_manager.filter(pk=row.pk).update(path="/002/")
    TreeNode._base_manager.bulk_create([TreeNode(path="/002/003/", parent=row)])
    assert TreeNode.objects.count() == 2
